# Dedicated CREW AI release agent — operator install (v1)

This is a separate infrastructure component, not a CREW AI application change and not an
extension of the existing CREW Games or Wedding deployers. It has **no network listener,
MCP endpoint, user-supplied shell, Git checkout mutation, auto-start timer, or ability to
install itself through the source-development bridge**. A VPS administrator must review
and install the worker once, independently of the bridge. The operator triggers the
fixed systemd unit after approving an exact release. A later dedicated, reviewed
host-to-bridge integration could queue this unit; it is not exposed by this change.

## v0.18.6 admission evidence

- Repository: `Prithvi7007/crew-ai`, only the current `main` SHA.
- Merged commit: `75e69cfa3a286ab2e4e4461f6553125570ec85fb` (PR #85).
- Previously live-validated commit: `37e2f5eab5819d8025a716715ad176785b567d62`.
- Both commits have the same Git tree: `7bc5b89782021b052a89820ec35a7af6e0a7f867`.
- Post-merge workflow: [50840574554](https://github.com/Prithvi7007/crew-ai/actions/runs/50840574554),
  successful on the exact merged SHA, three required jobs: verify, python-isolation,
  windows-recovery.
- Source artifact: `crew-ai-source-75e69cfa3a286ab2e4e4461f6553125570ec85fb`.
- First inspect the actual VPS paths and services. The worker expects the documented
  existing two-profile layout: `/opt/crew-ai/current` symlink, root-owned
  `/opt/crew-ai/releases/<full-sha>`, `crew-ai-profile@primary.service` and
  `crew-ai-profile@secondary.service`, independent `/var/lib/crew-ai-*` states
  and the existing inference lock. Unexpected layouts fail closed. Do not reconfigure
  unrelated services to make this worker pass.

## One-time independent installation

Review and merge the infrastructure-only PR. On the VPS, independently obtain a
clean, root-owned checkout of its reviewed Bridge revision. Do not use the dirty
source-development workspace or invoke a root installer through MCP. Review
`host/crew_ai_release_agent.py`, the systemd unit and installer first.
From the independently reviewed checkout, the operator runs:

```sh
sudo sh deploy/crew-ai-release/install.sh
```

The installer installs only worker code, its disabled-by-default oneshot unit, private
state/backup/configuration directories, and a sample approval. It does **not** alter
the application, Bridge container, existing release watcher, profiles, model,
proxy, credentials or databases. It deliberately refuses existing installation targets
rather than overwriting them. A partial installation or future installer upgrade needs
separate operator review.

## Stage the exact merged source

1. As the operator, retrieve the source ZIP and adjacent ZIP SHA-256 file
   from the successful GitHub Actions artifact above, using a trusted account.
   The outer Actions artifact is not the source ZIP. Place the two inner files
   under `/var/lib/crew-ai-release/inbox`, root-owned mode 0600:
   `crew-ai-0.18.6-75e69cfa3a28.zip` and
   `crew-ai-0.18.6-75e69cfa3a28.zip.sha256`.
2. Review and copy the root-owned approval example to
   `/etc/crew-ai-release/approved.json` (root:root 0600). Leave
   `maintenance_until_epoch` null while staging. This is an explicit pin to
   the tested Git tree and current merged main; the worker independently
   queries the public GitHub REST API, checks exact push workflow identity,
   all three successful jobs for the latest run attempt, and all Git blobs.
3. The operator runs:
   ```sh
   sudo /usr/bin/python3 -I /usr/local/lib/crew-ai-release/crew_ai_release_agent.py stage
   ```
   The worker checks the package checksum and release manifest, matches each
   Git blob, rejects traversal, links, extra files, oversized entries and
   duplicate names, and writes a fresh root-owned source directory at
   `/opt/crew-ai/releases/75e69cfa3a286ab2e4e4461f6553125570ec85fb`.
   It never overwrites an existing release. It does not touch `current`.
4. Independently prepare the release's Python 3.12 virtual environment
   at that exact final directory's `.venv` using a dedicated unprivileged
   build identity, not either production profile and never root pip execution.
   As in CREW AI's private-profile deployment guide, use the reviewed
   `requirements-engine-v2.txt` and `requirements-embedding.txt` from the
   candidate. Review dependency provenance and package build logs privately.
   The operator then seals the entire venv as root-owned, non-group/other-
   writable, service-readable code, with the original absolute venv path
   preserved. Never link to another profile's writable environment or package
   cache. The worker rejects missing/unsafe venvs and only allows internal
   links or the root-owned system Python interpreter links. Do not create
   a venv by running repository scripts as root. The venv is not a Git
   artifact; staging and sealing it remains an independent trusted
   operator step.

## Preflight and activation

Schedule an actual idle maintenance window. Independently exclude external
user ingress to CREW AI only (not to other applications) and ensure no in-flight
tasks/requests. Do not stop the shared model, disable other applications, expose
private listeners, or copy credentials. The worker checks both authenticated
loopback statuses, distinct credentials (cross-auth rejection), active Qwen4
availability, idle/queued status, durable run/scheduler counts, model lock and
backup space. It reads credentials directly from the fixed running profile
processes only to make authenticated probes; neither credentials nor account
content are included in output.

Set `maintenance_until_epoch` in the private approved manifest to an actual UTC
Unix expiry within the next hour, only after controlling ingress and confirming
the maintenance window. The worker requires that window for activation and
rechecks it before the code switch. The marker attests operator ingress control;
the agent does not modify proxy configuration.

Run the read-only checks and, if ready, start the fixed unit **as the independent
VPS operator**:

```sh
sudo /usr/bin/python3 -I /usr/local/lib/crew-ai-release/crew_ai_release_agent.py plan
sudo systemctl start crew-ai-release.service
sudo /usr/bin/python3 -I /usr/local/lib/crew-ai-release/crew_ai_release_agent.py status
```

The worker stops only the two existing CREW AI services, while holding the
shared inference lock. After confirming both are stopped, it creates private
SQLite online-backup API copies of each chat and graph database (with
`quick_check`) plus a tar snapshot of **each isolated state directory** without
dereferencing symlinks, under root-only
`/var/backups/crew-ai-release/<revision>-<job>`. Unprivileged subprocesses
perform the reads and root receives their bytes into private files. It records
SHA-256 receipts, revalidates current main/CI and the entire source, and swaps
the release symlink atomically. It starts both fixed units and requires both
authenticated statuses to report the approved SHA/version, actual Qwen4 model
discovery, and cross-profile rejection. Code is executed only by the existing
unprivileged profile services. Neither state nor secrets are copied between
accounts. The worker does not create users, change the reverse proxy, install
packages automatically or manipulate the model service.

Only `phase: passed` (or independently checked already-active identity) is
an activation receipt. After activation, keep ingress controlled until the
operator confirms a normal streamed chat, persisted history, scheduler and
cross-account isolation from both origins, in addition to the previously
completed synthetic live acceptance. Then end the maintenance window and clear
the approval's expiry. That final operator-facing acceptance is not part of
the offline unit suite, nor proven by the health check alone.

If pre-switch checks fail, no target changes; if failure follows stopping the
profiles, the worker attempts to start the previous release. On post-switch
failure it restores the prior code symlink and restarts/validates both
profiles. It deliberately **never automatically restores older databases over
potentially newer writes**. Private backup receipts are retained for separate
operator-reviewed compatible database restoration if required. A failed
rollback, interrupted nonterminal journal or unexpected host layout stops
further releases; investigate under maintenance before any new activation.
Never remove the inference lock or delete state directories or backups to
force a pass. This worker does not support destructive migrations. Review
schema compatibility and rollback before activating any future release.

## Verification and limits

Offline tests:
```sh
python -m unittest discover -s tests -p 'test_crew_ai_release_agent.py' -v
python -m py_compile host/crew_ai_release_agent.py
sh -n deploy/crew-ai-release/install.sh
```

The tests use mocked GitHub/systemd/profiles and synthetic local package and
SQLite files. The real host installation, permissions, build venv, live
preflight, activation and rollback are not certified by these tests. Human
installation and activation are explicitly outside the Bridge trust boundary.
The public GitHub API is unauthenticated and rate limited; failures stop the
release. For future compatible releases change only the independently
root-approved version, merge SHA, exact successful workflow run ID and
live-validated Git tree, not the application or worker. If the current main
changes before the release, stop rather than silently deploying another SHA.
