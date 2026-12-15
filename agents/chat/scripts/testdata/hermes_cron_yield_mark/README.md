# The release before the Hermes cron off-switch's mark

`cron_jobs_sync.py.fixture` and `profile_scaffold.py.fixture` are `agents/chat/scripts/cron_jobs_sync.py` and `agents/platform/scripts/profile_scaffold.py` as `main` had them at f1f095a4ff, before #5625's persistent mark. `test_hermes_cron_yield_mark.py` loads them to pin what a rollback to that release does to a marked job: its syncs give `enabled` back to the image, which is why the operator marks only jobs whose replacement that release also runs. Don't edit them; they stand for a release that has shipped.
