# Upgrade-table fragments

A fragment is one row of the "Breaking changes in recent releases" table on the upgrade page (`docs/site/src/content/docs/install/upgrade.md`) for a change that has not shipped in a release yet. Each is its own file, `<slug>.yaml`, with the slug in lowercase letters, digits and hyphens. It holds two keys: `change`, the row's Change cell, and `meets`, its "What an existing install meets" cell. A row moved here from the table also carries `origin`, the full commit that first added the row. Each cell holds at most 120 words and no `|`.

The docs site's build shows every fragment as a `pending` row on top of the table. Once a release contains the change, the release job's relabel pull request moves the row into the table under that release and deletes the fragment. `make docs-check-upgrade-releases` checks the fragments by the same rules as the table's rows.

A local `npm run build` in `docs/site` can show an old table after a change to the fragments alone, because Astro caches the page. Run `rm -rf node_modules/.astro` there first. CI builds are not affected.
