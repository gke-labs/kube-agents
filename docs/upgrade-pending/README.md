# Upgrade-table fragments

A fragment is one row of the "Breaking changes in recent releases" table on the upgrade page (`docs/site/src/content/docs/install/upgrade.md`) for a change that has not shipped in a release yet. Each is its own file, `<slug>.yaml`, with the slug in lowercase letters, digits and hyphens. It holds two keys: `change`, the row's Change cell, and `meets`, its "What an existing install meets" cell. Each cell holds at most 120 words and no `|`.

A fragment for a row your pull request adds never carries `origin`. `origin` is only for a pending row already on `main`'s table, which only the migration of those rows into fragments moves (#8356). It names the full commit that first added that row. A commit that exists only on a pull request's branch fails `make docs-check-upgrade-releases` once the pull request is squash-merged, because it isn't in `main`'s history. A wrong commit that is in that history passes the check but traces the row to the wrong release.

Run `npx prettier@3.9.6 --write <fragment>` on a new fragment before pushing (the version CI pins). CI's Prettier check covers it and `make docs-check-upgrade-releases` doesn't. Prettier wants double quotes, and single quotes only around text that itself holds a double quote.

The docs site's build shows every fragment as a `pending` row on top of the table. Once a release contains the change, the release job's relabel pull request moves the row into the table under that release and deletes the fragment. `make docs-check-upgrade-releases` checks the fragments by the same rules as the table's rows.

A local `npm run build` in `docs/site` can show an old table after a change to the fragments alone, because Astro caches the page. Run `rm -rf node_modules/.astro` there first. CI builds are not affected.
