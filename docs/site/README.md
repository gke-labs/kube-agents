# kube-agents docs site

Astro + [Starlight](https://starlight.astro.build/) source for the `kube-agents` documentation site.

## Local preview

```bash
cd docs/site
npm install
npm run dev
```

Open <http://localhost:4321/kube-agents/> in a browser. Edits to `src/content/docs/**/*.{md,mdx}` hot-reload.

## Build

```bash
npm run build         # emits static site to dist/
npm run preview       # serve dist/ locally on port 4321
```

## Layout

```text
docs/site/
├── astro.config.mjs         # base URL, sidebar, theme wiring
├── package.json
├── src/
│   ├── components/          # Hero, ThemeSelect, ThemeProvider overrides (dark-only)
│   ├── content/
│   │   ├── docs/            # every page in the site
│   │   └── content.config.ts
│   └── styles/theme.css     # palette + typography
└── public/                  # static assets
```

## Dependency overrides

`package.json` carries an npm `overrides` entry that pins `postcss-selector-parser` to `^7.1.6`
under `postcss-nested`. Versions below 7.1.6 parse flat selectors in quadratic time
(GHSA-rj75-hqrm-r3gf). The 6.x line has no fixed release, and `postcss-nested` 6, which
`@expressive-code/core` pulls in, declares `^6.1.1`.

An override replaces the declared range rather than checking against it. npm installs the pinned
version even when the consumer later declares a range that excludes it, and `npm ci` and `npm ls`
both exit 0. Nothing mechanical flags that conflict, so revisit this entry on every
`@astrojs/starlight` or expressive-code bump. Drop it once `@expressive-code/core` depends on
`postcss-nested` 7 or later, which pulls a fixed parser on its own.

## Adding a page

1. Create a `.md` or `.mdx` file under `src/content/docs/<section>/`.
2. Add frontmatter with at least `title:`. If the section auto-generates its sidebar (see `astro.config.mjs`), the page appears automatically.
3. Verify locally with `npm run dev`.

## CI

Two GitHub Actions workflows:

- **[`.github/workflows/docs-build.yml`](../../.github/workflows/docs-build.yml)** — starts on every PR and builds the site when `docs/site/**`, the upgrade-table fragments (`docs/upgrade-pending/**`, rendered by `scripts/render_upgrade_pending.py` with `scripts/check_upgrade_table_releases.py`) or the workflow itself changed, to catch Astro build errors and bad frontmatter (link and route validation runs in `make docs-check` / `.github/workflows/docs-check.yml`). Doesn't publish.
- **[`.github/workflows/docs-deploy.yml`](../../.github/workflows/docs-deploy.yml)** — publishes to GitHub Pages on push to `main` touching `docs/site/**`, `docs/upgrade-pending/**`, `scripts/render_upgrade_pending.py`, `scripts/check_upgrade_table_releases.py` or `.github/workflows/docs-deploy.yml`, and via `workflow_dispatch` (including automatic post-release dispatch from `.github/workflows/release-publish.yml`; see [`scripts/release/README.md`](../../scripts/release/README.md)). During the build, it stages `install.sh`, `uninstall.sh`, and `upgrade.sh` from the numerically highest published `X.Y.Z` GA GitHub Release (falling back to upstream releases on forks that publish none of their own) and verifies `BAKED_RELEASE_VERSION="<X.Y.Z>"` in `dist/`. See below.

## Publish from your fork

The deploy workflow will happily run on your fork, once you tell GitHub to accept a Pages build from Actions:

1. **Enable Pages.** In your fork's repo settings → Pages, set **Source** to **GitHub Actions**.
2. **Trigger the workflow.** Go to the **Actions** tab, pick **Docs Deploy**, click **Run workflow** on the `main` branch. Or just push a commit that touches `docs/site/**` — the workflow watches that path.
3. **Visit the site** at `https://<your-github-username>.github.io/kube-agents/` after the deploy completes (usually under 2 minutes).

The `astro.config.mjs` sets `base: '/kube-agents'`, matching the default Pages URL when the repo is named `kube-agents`. If you renamed the fork, edit `base` in `astro.config.mjs` to match the new URL segment.

## Published site

The upstream site is live at **<https://gke-labs.github.io/kube-agents/>**, published by
`docs-deploy.yml` on pushes to `main` touching `docs/site/**`, `docs/upgrade-pending/**`,
`scripts/render_upgrade_pending.py`, `scripts/check_upgrade_table_releases.py` or
`.github/workflows/docs-deploy.yml`, and on manual or post-release `workflow_dispatch`.

## Prettier

The repo enforces prettier on Markdown, YAML, and JSON. Run before committing:

```bash
npx prettier --write docs/site/src/content/docs/**/*.{md,mdx}
```

The `Prettier Check` workflow validates PRs.
