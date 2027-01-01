# CREW Development Bridge — Version 0.2 (private pilot)

A private MCP development bridge for `Prithvi7007/crew_games`, `Prithvi7007/crew-dev-bridge`, and `Prithvi7007/Wedding_Website_Final`. See [the wedding integration guide](docs/wedding_bridge.md).
The bridge also supports the standalone `Prithvi7007/Career-intelligence`
development repository; see [Career Intelligence activation](docs/career_intelligence_bridge.md).
CREW AI is a private development-only target; see [CREW AI activation](docs/crew_ai_bridge.md).

> **2026 reusable release extension:** The development source workflow now includes a
> separately installed, zero-argument production release agent for merged CREW
> commits. See [deploy/release/README.md](deploy/release/README.md). Deployment
> is **not** enabled simply by merging this repository: the root-owned agent
> requires a one-time audited host installation. The older v15 pinned deployment
> tools remain available for compatibility but are not the supported release path.


> **CREW Split production releases (opt-in):** A dedicated zero-argument release
> trigger can queue an exact, independently root-approved offline promotion.
> See [the operator installation and approval guide](deploy/crew-split-release/README.md).
> The general VPS terminal and existing release operations are unchanged.

> **REA Lite integration (opt-in):** Reuse the existing CREW Secure MCP Tunnel
> for three tightly scoped REA tools, backed by a separately approved
> unprivileged host Unix-socket relay. This does not expose REA's 229 upstream
> tools or add another tunnel. See [deploy/rea-bridge/README.md](deploy/rea-bridge/README.md).

This is a standalone service. It does **not** modify or mount the production `/opt/crew` app.

> **Status:** Source, static checks, and unit tests validated locally. Docker image builds,
> real GitHub write operations, MCP handshake, and ChatGPT connection **must be verified
> on your VPS before enabling write tools**. Do not treat this as a security audit.

## Architecture

```
ChatGPT → Secure MCP Tunnel → 127.0.0.1:8777 on VPS
                                    |
                  MCP Bridge container (GitHub-scoped credential)
                   |             |                 |
              /source       GitHub API         /queue jobs
              git tree     feature branches          |
                     commit + draft PR       Runner container
                                              - no network
                                              - no GitHub credential
                                              - no production mounts
                                              - read-only root filesystem
                                              - pytest / React build only
```

Never expose the bridge port on a public interface. The Docker Compose binds it to
`127.0.0.1` on the host. Use OpenAI's **Secure MCP Tunnel** rather than opening the
port directly. The tunnel provides a private connection; restrict which ChatGPT
workspace/users can use it. For a multi-user or public service, add proper OAuth 2.1
resource-server authorization before use.

## Tools (10)

| MCP tool | What it does |
|---|---|
| `crew_repo_status` | Inspect checkout, active branch, and changed files |
| `crew_read_file` | Read UTF-8 files with optimistic SHA-256 edit token |
| `crew_diff` | View bounded diff and untracked paths |
| `crew_create_branch` | Create new `feature/*` branch from `main` |
| `crew_write_file` | Write a UTF-8 file on a feature branch |
| `crew_apply_patch` | Validate and apply a bounded unified patch |
| `crew_start_check` | Queue `pytest` or `react_build` in isolated worker |
| `crew_check_status` | Read result of a queued check |
| `crew_commit_and_push` | Create GitHub commit only after BOTH checks pass |
| `crew_open_draft_pr` | Open draft PR into main; never merges |

### Source development restrictions

- Fixed, allowlisted repositories only: CREW, the development bridge, and Wedding V3. all three repositories target `main`.
- All writes require an active `feature/*` branch.
- Never merges PRs or deploys production.
- No arbitrary shell command execution or arbitrary network destinations.
- Only UTF-8 files up to 250 KB; patch max 125 KB; at most 30 changed files.
- No symlinks, binaries, `.env`, secrets, or `.github/workflows` edits.
- Source is copied into a snapshot before checks; runner doesn't receive a GitHub token.
- Both offline pytest and Vite build must pass on the **exact current working-tree fingerprint** before pushing.
- Important actions are auditable at `audit/events.jsonl` (gateway-only mount).
- The container isolation is defense in depth, **not a replacement for VM isolation and CI review**.

### Opt-in VPS maintenance

The separate root-capable terminal can perform production maintenance such as
checking upload configuration, toggling feature flags, restarting the affected
service on its current image and verifying the change. Use `crew_vps_prepare`,
show the exact command, SHA-256 and effects, and obtain explicit chat approval
before submitting its matching ticket and digest to `crew_vps_execute`.
A changed command requires fresh review. Check `crew_vps_job_status` before
considering a retry. A ticket does not prove approval.

These are MCP instructions for the client. They do not add host-side enforcement.
Keep releases on their dedicated paths and do not change Bridge authorization
through the terminal. The restricted `crew_vps_exec` diagnostic is unchanged.

## Setup (VPS operator)

### 1. Prerequisites

- A VPS with Docker Engine and Docker Compose v2, sufficient resources for a 2 GiB test worker.
- A working `git` command. Do not reconfigure/restart the production Flask service.
- A **fine-grained GitHub personal access token** restricted to repository `Prithvi7007/crew_games`:
  - Metadata: read (mandatory default)
  - Contents: read and write
  - Pull requests: read and write
- Access to [Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)
  and permission to create a custom MCP app in your ChatGPT workspace.
- **Never paste tokens into ChatGPT**, shell command history, or a git repository.

### 2. Unpack separately from production

Copy the ZIP to your VPS using your normal SCP/SFTP tool, then:

```bash
sudo mkdir -p /opt/crew-dev-bridge
sudo unzip -o /tmp/crew-dev-bridge-v0.1.zip -d /opt/crew-dev-bridge
cd /opt/crew-dev-bridge
```

Replace `/tmp/crew-dev-bridge-v0.1.zip` with the actual uploaded ZIP path.

### 3. Bootstrap

**Review `compose.yaml`, `bridge/core.py`, and `scripts/bootstrap.sh` before running.**

```bash
cd /opt/crew-dev-bridge
bash scripts/bootstrap.sh
sudo docker compose ps
sudo docker compose logs --tail=80 bridge
sudo docker compose logs --tail=80 runner
```

The bootstrap script prompts securely (no echo) for the token on first run,
clones the public repository into `source/`, builds the isolated test runner,
and starts the two containers. It configures group-private queue folders and an isolated UID for repository-controlled test processes. It creates `secrets/` with restricted filesystem
permissions. If your Docker user already has access to the daemon, `sudo` may
not be necessary for Compose, but use one consistent Docker context.

**Do not run the bootstrap if your VPS is short on disk/memory or if you have
not taken a VPS snapshot/backup.** Docker installation itself is outside the
scope of this package. Do not blindly install a new Docker daemon on a
production host without checking its effect on firewall and existing services.

### 4. Verify private local MCP endpoint

From the VPS, confirm that only localhost is published:

```bash
sudo docker compose ps
ss -lnt | grep 8777
```

Then issue an MCP handshake:

```bash
curl -sS --max-time 15 -X POST http://127.0.0.1:8777/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"crew-smoke","version":"0.1"}}}'
```

Expected: a JSON-RPC initialize response advertising an MCP server. An MCP
SDK version mismatch or server error is a stop condition—don't open the tunnel.

### 5. Connect ChatGPT through the secure tunnel

Follow the [official Secure MCP Tunnel instructions](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels).
Point the tunnel's local destination to `http://127.0.0.1:8777/mcp` and keep
its runtime credentials in the tunnel process only. Register the tunnel as a
custom MCP app in ChatGPT, inspect the listed tools, and restrict who can call
write actions. **Do not make port 8777 public.**

ChatGPT account/workspace entitlement matters: full write-enabled custom MCP
apps may not be available on every plan or workspace. A working VPS server
alone does not guarantee this ChatGPT conversation can invoke it.

### 6. Dry-run the first CREW feature

1. Invoke `crew_repo_status` and confirm branch `main`, clean tree.
2. Create `feature/season-badges-foundation`.
3. Use `crew_apply_patch` with the existing approved badge foundation patch.
4. Start `pytest` and `react_build`, polling each check's ID for results.
5. Inspect `crew_diff` and `audit/events.jsonl`; resolve any failing tests.
6. Call `crew_commit_and_push` only when BOTH checks pass.
7. Create a **draft** PR for human review and wait for GitHub CI before merge.

## Troubleshooting / rollback

```bash
cd /opt/crew-dev-bridge
sudo docker compose logs --tail=150 bridge runner
sudo docker compose down
```

`docker compose down` stops the bridge without affecting `/opt/crew`, and
retains `source/`, `queue/`, `audit/`, and `secrets/`. To rotate the GitHub token,
update `secrets/github_token` outside any tracked source and restart the bridge.
Revoke the token in GitHub immediately if compromised.

Don't remove `source/` while a check is running. The bridge intentionally has no
PR merge/deployment tools; deploy CREW through your existing controlled workflow.

## Known v0.2 limitations

- The gateway uses a private tunnel and workspace controls rather than its own
  user-level OAuth 2.1 authorization; keep this **single-admin/private**.
- The test worker uses Docker container containment, not a separate virtual machine. Its small supervisor runs as root with only CHOWN/SETUID/SETGID inside the container in order to drop each test subprocess to UID 10002. The development source and tests remain untrusted.
- The bridge maintains one active feature branch at a time, not parallel workspaces.
- `runner/Dockerfile` locks Python requirements to the repo file and npm to the
  repo lockfile **at image build time**. Rebuild it after dependency updates.
- GitHub push API and MCP handshake haven't been verified here against live
  credentials; test them on a disposable feature branch before real changes.
- Results aren't cryptographically attested: always review GitHub CI and the
  patch before merging. Never allow unreviewed code to reach production.

### Opt-in exact-target CREW AI source writes

The new scoped write and verification tools are **disabled by default**.
The Bridge operator must explicitly configure `CREW_SCOPED_WRITE_TARGETS_JSON`
as a JSON list of exact repository selector, feature branch and source path
triples. E.g. `[{"repository":"crew_games","branch":"feature/disposable-test","path":"docs/test.md"}]`
is an illustrative disposable target, not a deployment recommendation.

The scoped write requires the exact active feature branch HEAD and expected
file SHA-256 (or `NEW` for a missing file in an existing directory). All checks,
publication, hash verification and audit occur under the shared workspace
lock. The independent scoped verification tool returns the observed hash
without returning the source text. No checkout, GitHub mutation, commit,
push, release or production access is included. Legacy Bridge tools remain
unchanged. The workspace must remain isolated from other filesystem writers;
the lock serializes supported Bridge operations, not arbitrary host processes.

Use these scoped operations only through the separately authenticated and
policy-pinned CREW AI write relay after exact user approval. Do not configure
real write targets before reviewing the relay, staging with a disposable
feature branch, and verifying authorization, receipt and rollback behavior.
If any acknowledgement is lost, reconcile the actual target using the
verification tool before another write; do not automatically retry.

## Manifest delivery (optional)

See [existing-agent exact manifest delivery](docs/manifest-delivery.md) for the independently qualified, plan-bound delivery path. Existing release tools and default behavior are unchanged.
