# CREW AI development target

The selector `crew-ai` (also `crew_ai` or `Prithvi7007/crew-ai`) maps only to the private repository `Prithvi7007/crew-ai`, base branch `main`, and independent checkout `/crew-ai-source`. The bridge never mounts the live CREW AI release, chat database or app credentials, and never merges PRs. Existing Personal project write approvals remain mandatory.

## Operator activation

- Provision a fine-grained GitHub PAT scoped only to `Prithvi7007/crew-ai` with Contents read/write, Pull requests read/write and Metadata read. Enter it only in the hidden VPS bootstrap prompt, or use the host's secure secret-provisioning mechanism to create `secrets/crew_ai_github_token` (owner 10001, mode 0600). Never paste it into chats or log it. The dedicated file is read by the bridge but not mounted in the offline worker.
- Review and merge the source PR, preserve existing Bridge workspaces/credentials/queue, and rebuild the bridge and worker in a maintenance window using the existing bootstrap mechanism. Verify the new checkout points at the fixed HTTPS remote. The private fetch uses a temporary credential header only for this remote and refuses arbitrary remote/repository targets.
- Confirm `crew_repo_status(repository="crew-ai")` reports the correct repository and production_access=false. Check every existing repository selector and production health before allowing writes.
- Create a disposable feature branch only after approval, perform a small source change, run both offline checks and inspect the diff before pushing or opening a draft PR.

## Offline checks

Both `crew_ai_backend_tests` (pytest, using reviewed Python 3.12 dependency pins) and `crew_ai_js_tests` (the three CI Node regression suites) must pass for the exact current source fingerprint. The worker remains offline, unprivileged and without credentials or live application mounts. Browser, Windows recovery, Docker sandbox isolation and full release packaging remain GitHub CI checks; the offline gates do not substitute for them. Update trusted dependency pins deliberately when CREW AI changes dependencies.

Application deployment remains separate: use the existing CREW AI release process with an exact reviewed host command, isolated staging, backup, verified merged-main package and explicit activation approval. This repository registration neither creates a release agent nor authorizes production changes.
