// Puts the upgrade table's `pending` rows on the upgrade page at build time.
//
// Each unshipped change is a fragment under docs/upgrade-pending/ (#8356), so
// two pull requests never edit the same lines of the page. The page holds the
// released rows only. While the page is compiled, this asks
// scripts/render_upgrade_pending.py for one `pending` row per fragment, in the
// order of their change text, and puts them on top of the "Breaking changes in
// recent releases" table. Nothing is written to the source tree.
//
// It is an Astro integration that adds a Markdown plugin to the configured
// processor, as Starlight adds its own (Sätteri, Astro's default, reads
// `mdastPlugins`). With no fragment it leaves the page alone and does not run
// Python; with fragments it needs python3 with PyYAML, as the check that
// validates them does (the GitHub runner image's python3 provides it). A
// renderer failure, or a page with no such table, fails the build rather than
// publish the table with a change left out.
//
// Astro caches each compiled page in its content store, keyed on the page's
// own source, so a local `npm run build` after a change to the fragments
// alone can reuse the old table. CI builds from a clean checkout and is not
// affected. `astro dev` watches the fragments and the renderer (addWatchFile
// below) and restarts on a change. For a local build, clear the cache first:
// `rm -rf node_modules/.astro`. No supported hook lets an integration add the
// fragments to what the store is keyed on, so this does not try.
import { execFileSync } from 'node:child_process';
import { existsSync, readdirSync, statSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

const REPO = fileURLToPath(new URL('../../../', import.meta.url));
const FRAGMENT_DIR = fileURLToPath(
  new URL('../../upgrade-pending/', import.meta.url),
);
const FRAGMENT_README = 'README.md';
const RENDERER = fileURLToPath(
  new URL('../../../scripts/render_upgrade_pending.py', import.meta.url),
);
// The renderer imports its parsing, sorting and row format from here.
const RENDERER_LIBRARY = fileURLToPath(
  new URL('../../../scripts/check_upgrade_table_releases.py', import.meta.url),
);
const PAGE_SUFFIX = '/install/upgrade.md';
const TABLE_HEADING = 'Breaking changes in recent releases';
// A table's source starts with its header row and its separator row.
const TABLE_HEADER_LINES = 2;
const NAME = 'kube-agents-upgrade-pending';

// Any entry but the README counts, as in the renderer, so a misnamed
// fragment (`my-change.yml`) runs the renderer, which fails the build on it,
// rather than being left out of the page in silence.
function hasFragments() {
  return (
    existsSync(FRAGMENT_DIR) &&
    readdirSync(FRAGMENT_DIR).some((name) => name !== FRAGMENT_README)
  );
}

function pendingRows() {
  return execFileSync('python3', [RENDERER], { cwd: REPO, encoding: 'utf8' });
}

// A Sätteri plugin factory: called once per compiled document, it returns no
// plugin for any page but the upgrade page, or when there is nothing to add.
function upgradePendingPlugin({ fileURL }) {
  if (!fileURL) return null;
  const page = fileURLToPath(fileURL).replaceAll('\\', '/');
  if (!page.endsWith(PAGE_SUFFIX) || !hasFragments()) return null;
  const rows = pendingRows().trimEnd();
  if (!rows) return null;
  let headingEnd = null;
  let done = false;
  return {
    name: NAME,
    options: { position: true },
    heading(node, ctx) {
      if (
        headingEnd === null &&
        ctx.textContent(node).trim() === TABLE_HEADING
      ) {
        headingEnd = node.position.end.offset;
      }
    },
    table(node, ctx) {
      if (
        done ||
        headingEnd === null ||
        node.position.start.offset < headingEnd
      ) {
        return undefined;
      }
      done = true;
      const lines = ctx.source
        .slice(node.position.start.offset, node.position.end.offset)
        .split('\n');
      const table = [
        ...lines.slice(0, TABLE_HEADER_LINES),
        ...rows.split('\n'),
        ...lines.slice(TABLE_HEADER_LINES),
      ];
      return { raw: table.join('\n') };
    },
    after() {
      if (!done) {
        throw new Error(
          `${page}: no table under "${TABLE_HEADING}" to put the pending rows in`,
        );
      }
    },
  };
}

export default function upgradePending() {
  return {
    name: NAME,
    hooks: {
      'astro:config:setup': ({ config, addWatchFile }) => {
        const plugins = config.markdown?.processor?.options?.mdastPlugins;
        if (!Array.isArray(plugins)) {
          throw new Error(
            `${NAME}: the Markdown processor takes no mdastPlugins, so the upgrade table's pending rows cannot be added`,
          );
        }
        plugins.push(upgradePendingPlugin);
        // So `astro dev` restarts when a fragment or the renderer changes.
        addWatchFile(RENDERER);
        addWatchFile(RENDERER_LIBRARY);
        if (existsSync(FRAGMENT_DIR) && statSync(FRAGMENT_DIR).isDirectory()) {
          addWatchFile(FRAGMENT_DIR);
          for (const name of readdirSync(FRAGMENT_DIR)) {
            addWatchFile(join(FRAGMENT_DIR, name));
          }
        }
      },
    },
  };
}
