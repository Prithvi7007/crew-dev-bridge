#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
if ! command -v docker >/dev/null || ! docker compose version >/dev/null 2>&1; then
  echo 'Docker with Compose v2 is required. Stop: nothing installed.' >&2
  exit 1
fi
if [ -e source ] && [ ! -d source/.git ]; then
  echo 'source/ exists but is not a Git checkout; refusing to overwrite.' >&2
  exit 1
fi
mkdir -p queue/{jobs,results,snapshots} secrets audit
if [ ! -f secrets/github_token ]; then
  echo 'Create a fine-grained GitHub token scoped ONLY to Prithvi7007/crew_games.'
  echo 'Repository permissions: Contents read/write; Pull requests read/write; Metadata read.'
  read -r -s -p 'Paste token (input hidden): ' token; echo
  if [ -z "$token" ]; then echo 'Missing token' >&2; exit 1; fi
  (umask 077; printf '%s\n' "$token" > secrets/github_token)
  unset token
fi
if [ ! -d source/.git ]; then
  git clone --no-tags --branch main https://github.com/Prithvi7007/crew_games.git source
fi
if [ -e wedding-source ] && [ ! -d wedding-source/.git ]; then
  echo 'wedding-source/ exists but is not a Git checkout; refusing to overwrite.' >&2
  exit 1
fi
if [ ! -d wedding-source/.git ]; then
  git clone --no-tags --branch main https://github.com/Prithvi7007/Wedding_Website_Final.git wedding-source
fi
if [ ! -f secrets/wedding_github_token ]; then
  echo 'Create a fine-grained GitHub token scoped ONLY to Prithvi7007/Wedding_Website_Final.'
  echo 'Repository permissions: Contents read/write; Pull requests read/write; Metadata read.'
  read -r -s -p 'Wedding repository token (input hidden): ' wedding_token; echo
  if [ -z "$wedding_token" ]; then echo 'Missing wedding token' >&2; exit 1; fi
  (umask 077; printf '%s\n' "$wedding_token" > secrets/wedding_github_token)
  unset wedding_token
fi
if [ -e career-source ] && [ ! -d career-source/.git ]; then
  echo 'career-source/ exists but is not a Git checkout; refusing to overwrite.' >&2
  exit 1
fi
# The main branch must be initialized before the regular feature-only workflow.
if [ ! -d career-source/.git ]; then
  git clone --no-tags --branch main https://github.com/Prithvi7007/Career-intelligence.git career-source
fi
if [ ! -f secrets/career_github_token ]; then
  echo 'Create a fine-grained GitHub token scoped ONLY to Prithvi7007/Career-intelligence.'
  echo 'Repository permissions: Contents read/write; Pull requests read/write; Metadata read.'
  read -r -s -p 'Career Intelligence repository token (input hidden): ' career_token; echo
  if [ -z "$career_token" ]; then echo 'Missing career token' >&2; exit 1; fi
  (umask 077; printf '%s\n' "$career_token" > secrets/career_github_token)
  unset career_token
fi
if [ -e bolt-source ] && [ ! -d bolt-source/.git ]; then
  echo 'bolt-source exists but is not a Git checkout; refusing to overwrite.' >&2
  exit 1
fi
if [ ! -d bolt-source/.git ]; then
  git clone --no-tags --branch main https://github.com/Prithvi7007/Bolt_ai.git bolt-source
fi
# CREW AI is private. Its credential is independent of other targets.
if [ -e crew-ai-source ] && [ ! -d crew-ai-source/.git ]; then
  echo 'crew-ai-source exists but is not a Git checkout; refusing to overwrite.' >&2
  exit 1
fi
if [ ! -f secrets/crew_ai_github_token ]; then
  echo 'Create a fine-grained GitHub token scoped ONLY to Prithvi7007/crew-ai.'
  echo 'Repository permissions: Contents read/write; Pull requests read/write; Metadata read.'
  read -r -s -p 'CREW AI repository token (input hidden): ' crew_ai_token; echo
  if [ -z "$crew_ai_token" ]; then echo 'Missing token' >&2; exit 1; fi
  (umask 077; printf '%s\n' "$crew_ai_token" > secrets/crew_ai_github_token)
  unset crew_ai_token
fi
if [ ! -d crew-ai-source/.git ]; then
  # The temporary header is not written to Git config, the URL or argv.
  crew_ai_header="Authorization: Basic $(printf 'x-access-token:%s' "$(cat secrets/crew_ai_github_token)" | base64 -w0)"
  GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.https://github.com/Prithvi7007/crew-ai.git.extraHeader \
    GIT_CONFIG_VALUE_0="$crew_ai_header" GIT_TERMINAL_PROMPT=0 \
    git -c credential.helper= -c http.followRedirects=false clone --no-tags --branch main https://github.com/Prithvi7007/crew-ai.git crew-ai-source
  unset crew_ai_header
fi
# The runner image is built ONLY at setup/rebuild; it does not have production mounts.
# Use a temporary combined Docker build context for the pinned repo dependencies and worker.
mkdir -p .runner-context
cp source/requirements.txt .runner-context/requirements.txt
cp wedding-source/requirements.txt .runner-context/wedding-requirements.txt
mkdir -p .runner-context/frontend .runner-context/runner
cp source/frontend/package.json source/frontend/package-lock.json .runner-context/frontend/
cp runner/worker.py runner/bolt-requirements.txt runner/crew-ai-requirements.txt .runner-context/runner/
docker build --pull -t crew-dev-runner:local -f runner/Dockerfile .runner-context
rm -rf .runner-context
chown -R 10001:10001 source wedding-source career-source bolt-source crew-ai-source queue secrets audit
chmod 0700 secrets audit
# The bridge (10001:10001) and runner supervisor (0:10001) share
# a group-private queue; test subprocesses (10002:10002) cannot enter.
chmod 2770 queue queue/jobs queue/results queue/snapshots
chmod -R g+rwX queue
chmod 0600 secrets/github_token secrets/wedding_github_token secrets/career_github_token secrets/crew_ai_github_token
docker compose up -d --build
printf '\nLocal MCP endpoint: http://127.0.0.1:8777/mcp\n'
printf 'NEXT: configure a Secure MCP Tunnel; do not publicly expose this port.\n'
