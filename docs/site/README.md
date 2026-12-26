# kube-agents docs site

Astro + [Starlight](https://starlight.astro.build/) source for the `kube-agents` documentation site.

## Local preview

```bash
cd docs/site
npm install
npm run dev
```

Open <http://localhost:4321/> in a browser. Edits to `src/content/docs/**/*.{md,mdx}` hot-reload.

## Build

```bash
npm run build         # emits static site to dist/
npm run preview       # serve dist/ locally on port 4321
```

## Layout

```text
docs/site/
├── astro.config.mjs         # base URL, sidebar, theme wiring
├── install-bootstrap.sh     # lightweight installer bootstrapper stamped into public/install.sh at deploy
├── package.json
├── src/
│   ├── components/          # Hero, ThemeProvider (light default + dark toggle), ChatDemo, WebConsoleDemos
│   ├── content/
│   │   ├── docs/            # every page in the site
│   │   └── content.config.ts
│   └── styles/theme.css     # palette + typography
└── public/                  # static assets
```

## Dependency overrides

`package.json` carries three npm `overrides` entries.

The first pins `postcss-selector-parser` to `^7.1.6` under `postcss-nested`. Versions below 7.1.6
parse flat selectors in quadratic time (GHSA-rj75-hqrm-r3gf). `postcss-nested` 7, which
`@expressive-code/core` pulls in, declares `^7.0.0`, a range that still admits the versions below
7.1.6.

An override replaces the declared range rather than checking against it. npm installs the pinned
version even when the consumer later declares a range that excludes it, and `npm ci` and `npm ls`
both exit 0. Nothing mechanical flags that conflict, so revisit each entry on every
`@astrojs/starlight` or expressive-code bump. Drop the first entry once `postcss-nested` declares
`^7.1.6` or later, which pulls a fixed parser on its own.

The second pins `domutils` to `^4.1.2` for GHSA-42h4-gpjh-8xhf: `removeSubsets()` takes quadratic
time on many nodes. `css-select` 6, which `svgo` pulls in, declares `^3.2.2`, and no 3.x release of
`domutils` has the fix. This entry crosses a major version, so it is the conflict the paragraph
above describes. `domutils` 4 is ESM-only and needs Node.js 20.19 or later. 4.1.2 is also the first
release that declares `dom-serializer` `^3.2.0`, which has the fix for GHSA-q2fm-67v7-6h8w. `domutils` 4
no longer exports `isTag`, which the default adapter of `css-select` 6 calls, so `css-select` 6
works here only with an adapter of the caller. `svgo`, its one user in this tree, passes its own
adapter, with its own `removeSubsets`. A new package that uses `css-select` 6 with the default
adapter fails at run time, and `npm ci` does not show it. The site build does not test this entry,
for the reason the next paragraph gives. Revisit the entry on every
`astro` or `svgo` bump, and drop it once `svgo` asks for a `css-select` whose `domutils` range
starts at 4.1.2 or later.

The third pins `css-what` to `^8.1.0` for GHSA-2xp8-p559-r942, GHSA-9j36-46c5-8qff and
GHSA-4x64-245j-54h4. `svgo` 4, which `astro` pulls in, and its `css-select` 6 both declare `^7.0.0`,
and no 7.x release has the fixes. This entry also crosses a major version. `css-what` 8 is
ESM-only and keeps the exports of 7 (`parse`, `stringify`, `isTraversal` and the token types).
The site build does not load `svgo`: `astro` imports it only when `experimental.svgOptimizer` is
set, and `astro.config.mjs` does not set it. So the build does not test this entry. `css-what`
8.1.0 also parses and writes some selectors differently from 7 (it rejects a name that starts
with an unescaped `{`, `@` or `(`, and `stringify` escapes more characters). Check the SVG output
before you turn the optimizer on. Revisit the entry on every `astro` or `svgo` bump, and drop it
once both `svgo` and its `css-select` declare `^8.1.0` or later.

## Adding a page

1. Create a `.md` or `.mdx` file under `src/content/docs/<section>/`.
2. Add frontmatter with at least `title:`. If the section auto-generates its sidebar (see `astro.config.mjs`), the page appears automatically.
3. Verify locally with `npm run dev`.

## CI

Two GitHub Actions workflows:

- **[`.github/workflows/docs-build.yml`](../../.github/workflows/docs-build.yml)** — starts on every PR and builds the site when `docs/site/**`, the upgrade-table fragments (`docs/upgrade-pending/**`, rendered by `scripts/render_upgrade_pending.py` with `scripts/check_upgrade_table_releases.py`) or the workflow itself changed, to catch Astro build errors and bad frontmatter (link and route validation runs in `make docs-check` / `.github/workflows/docs-check.yml`). Doesn't publish.
- **[`.github/workflows/docs-deploy.yml`](../../.github/workflows/docs-deploy.yml)** — publishes to GitHub Pages on push to `main` touching `docs/site/**`, `docs/upgrade-pending/**`, `scripts/render_upgrade_pending.py`, `scripts/check_upgrade_table_releases.py`, `scripts/stage_validated_capabilities.py` or `.github/workflows/docs-deploy.yml`, and via `workflow_dispatch` (including automatic post-release dispatch from `.github/workflows/release-publish.yml`; see [`scripts/release/README.md`](../../scripts/release/README.md)). During the build, it stamps `docs/site/install-bootstrap.sh` into `public/install.sh` (with the numerically highest published `X.Y.Z` GA GitHub Release, its `install.sh` SHA-256, and its source repository slug), extracts `uninstall.sh` and `upgrade.sh` verbatim from that same release (falling back to upstream releases on forks that publish none of their own), and verifies the stamps in `dist/`. It also stages the Validated Capabilities page's data (`scripts/stage_validated_capabilities.py`): the list the newest GA release carries, or the newest one that carries one. A local build or `docs-build.yml` stages nothing, and the page then says no list was staged. See below.

## Publish from your fork

The deploy workflow will happily run on your fork, once you tell GitHub to accept a Pages build from Actions:

1. **Enable Pages.** In your fork's repo settings → Pages, set **Source** to **GitHub Actions**.
2. **Trigger the workflow.** Go to the **Actions** tab, pick **Docs Deploy**, click **Run workflow** on the `main` branch. Or just push a commit that touches `docs/site/**` — the workflow watches that path.
3. **Visit the site** at `https://<your-github-username>.github.io/kube-agents/` after the deploy completes (usually under 2 minutes).

The `astro.config.mjs` serves from the root custom domain (`https://kubeagents.dev/`, `base: '/'`), and site pages and assets use root-absolute paths (`/...`). Publishing a fork under a GitHub Pages project subpath (`https://<your-github-username>.github.io/kube-agents/`) requires both setting `BASE` in `astro.config.mjs` and rewriting root-absolute links and asset paths in `docs/site/src/content/docs/` (or configuring a root custom domain on the fork).

## Published site

The upstream site is live at **<https://kubeagents.dev/>**, published by
`docs-deploy.yml` on pushes to `main` touching `docs/site/**`, `docs/upgrade-pending/**`,
`scripts/render_upgrade_pending.py`, `scripts/check_upgrade_table_releases.py`,
`scripts/stage_validated_capabilities.py` or `.github/workflows/docs-deploy.yml`, and on manual or post-release `workflow_dispatch`.

## Prettier

The repo enforces prettier on Markdown, YAML, and JSON. Run before committing:

```bash
npx prettier --write docs/site/src/content/docs/**/*.{md,mdx}
```

The `Prettier Check` workflow validates PRs.
