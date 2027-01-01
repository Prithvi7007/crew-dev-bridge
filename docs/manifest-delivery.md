# Existing Bridge: exact manifest delivery

The optional target on the existing crew_release_capabilities,
crew_release_plan, crew_release_execute and crew_release_status tools delegates
to the existing Developer BOX operator executable. Omit target to retain the
prior fixed CREW release behavior and wire contract. No new service, tool,
controller, arbitrary terminal deployment, or client-supplied command is added.

An authorized host operator must first deploy and independently qualify the
updated operator and this existing release agent. In root-owned mode 0600
`/etc/crew-release/operator.json`, pin:

- version: `crew-bridge-delivery/v1`
- python: actual existing versioned operator venv interpreter
  (`/opt/crew-operator-<8hex>/venv/bin/python`)
- operator: actual existing operator zipapp
  (`/opt/crew-operator-<8hex>/crew-operator.pyz`)
- operator_sha256: exact SHA-256 of that package
- targets: list of explicitly qualified and enrolled target identifiers

The service only invokes fixed operator arguments and verifies the protected
configuration/package. The operator verifies independently signed offline CI,
the immutable plan, original receipts, and one real owner-signed merge-and-release
authorization before changing anything. The protected policy is opt-in; do not
use this path to work around an unprotected branch, missing trusted evidence,
unenrolled app, or unavailable approval. Existing specialized agents are not
changed, and the terminal's deployment/authorization restriction remains.

Workflow:

1. plan(target) -> exact plan_digest and approval_binding.
2. Obtain the actual owner signature on that binding through the existing
   trusted independent operator channel; retain the original verified receipts.
3. execute(target, plan_digest) -> queued job (never a success claim).
4. status(target) -> durable result. Verify the actual live service and OAuth
   if required. An uncertain outcome is quarantined, not replayed. The
   operator's existing per-candidate journal remains authoritative and is
   retained alongside the Bridge's last-job status.

New operator actions, private tokens, approval file creation, target
provisioning and host installation are not exposed as arbitrary MCP commands.
The service retains its existing Unix peer check and shares its one-job lock
with legacy releases. The new optional state-directory access is only for
the existing operator's journal and qualified backup scope. Deployment
requires real host qualification of the systemd/Docker/credential boundaries;
local fixtures are not production deployment evidence.
