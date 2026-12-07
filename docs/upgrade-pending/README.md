# Upgrade-table fragments

A fragment is one row of the "Breaking changes in recent releases" table on the upgrade page (`docs/site/src/content/docs/install/upgrade.md`) for a change that has not shipped in a release yet. Each is its own file, `<slug>.yaml`, with the slug in lowercase letters, digits and hyphens. It holds two keys: `change`, the row's Change cell, and `meets`, its "What an existing install meets" cell. Each cell holds at most 120 words and no `|`.

A new fragment never carries `origin`, and that includes a pull request moving its own pending row out of the table. `origin` names the full commit that first added a row already on `main`, and only the migration of `main`'s pending rows sets it. With any other commit, `make docs-check-upgrade-releases` fails once the pull request is squash-merged, because that commit isn't in `main`'s history.

The docs site's build shows every fragment as a `pending` row on top of the table. Once a release contains the change, the release job's relabel pull request moves the row into the table under that release and deletes the fragment. `make docs-check-upgrade-releases` checks the fragments by the same rules as the table's rows.

A local `npm run build` in `docs/site` can show an old table after a change to the fragments alone, because Astro caches the page. Run `rm -rf node_modules/.astro` there first. CI builds are not affected.
