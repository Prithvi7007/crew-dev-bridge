# Dedicated CREW Split release operation

A narrow addition to the existing Bridge. No Developer BOX controller enrollment,
new generic deployment controller, GitHub Actions bypass, or changes to the
root terminal's authorization. The Bridge exposes only
`crew_split_release_capabilities`, `crew_split_release_plan`,
`crew_split_release_execute`, and `crew_split_release_status`.
All have zero arguments. The Bridge container sees the new UNIX socket read-only,
not Docker, production files, approvals, scripts, tokens, or logs.

The separate root service authenticates Linux peer UID 10001 and will execute
only the fixed, independently reviewed offline promotion package exclusively
installed by the actual VPS administrator in `/etc/crew-split-release`.
It cannot create an approval, choose a script or path from MCP, alter source,
use a bypass endpoint, or retry an uncertain mutation. The root-owned approval
is a one-use operational gate, not the proposed Developer BOX signed controller.

## One-time operator installation

Review and merge the Bridge source PR independently. Check out merged Bridge
main in a clean, root-owned checkout on the VPS. Review the service, installer,
host code, and shared socket group 986. Only the independent administrator runs

```sh
sudo sh deploy/crew-split-release/install.sh
```

This installs and starts the idle host gate, but does not approve or deploy
anything. Recreate only the Bridge container from the reviewed checkout
using the existing authorized Bridge deployment workflow so the new module and
read-only mount take effect. Do not rebuild or restart unrelated production apps.
Confirm that the new capabilities/plan/status tools are exposed and that plan
refuses when no approval exists. Existing root terminal, CREW Games and Wedding
release tools are unchanged.

## Per-release operator gate

For PR42 retain the already accepted image and all native offline evidence.
The existing PR42 manual promotion review package supplies the promotion script,
fresh GitHub merge-proof generator, acceptance summary and checksums. This bridge
change does NOT claim to have qualified or executed that promotion script.
The VPS administrator must review the script, confirm the manual promotion
preflight, backup space, exclusive writers/maintenance window, and actual
production baseline. A fresh authenticated GitHub merge proof must exactly
identify merged main, both parents, the tested head and identical tree.

Independently install the reviewed promotion script at
`/etc/crew-split-release/promote.sh` and freshly retrieved JSON proof at
`/etc/crew-split-release/merge-proof.json`, root:root mode 0600; the config
directory is root-only 0700. The approved script must accept
`--promote <fresh-proof-json>`, validate the exact image, native offline evidence,
database and live baseline, rehearse the backup/migrations, preserve data and
verify health as in the PR41 manual process. Do not use an unreviewed script.

Copy the **non-authorizing** example to a private working file; set a fresh
random 32-hex approval ID, exact script/proof SHA-256, verified release metadata,
and expiry epoch less than or equal to the proof retrieval time plus 900
seconds and in the next 15 minutes. Independently install the completed
manifest as `approved.json`, root:root 0600. The agent rejects mismatched,
expired, consumed or unapproved bytes. Root-only approval is the independent
authorization; an MCP request cannot create or change it.

Read the fixed plan. Only when it matches the intended release and after explicit
user approval request the fixed execute tool. Poll status, don't infer completion
from queued. The gate copies script/proof into a private one-use job directory,
pins their hashes, records queued/running before launch, and validates exact
activated revision and both local/public health endpoints before reporting passed.
An already-running, failed or interrupted job blocks future starts. Logs and
receipts remain root-only under `/var/lib/crew-split-release`; the Bridge publishes
only sanitized phase/result fields. A timeout or crash may have left database
or app changes; the independent owner must reconcile and archive the private
state before authorizing a new job. Never replay a consumed approval or
automatically restore/overwrite the production database.

## Verification boundary

Focused offline contract tests exercise approval identity, hash/expiry checks,
invalid requests, one-use consumption, fixed subprocess arguments and failure
journaling. They do not run the promotion script, connect to production, or repeat
any PR42 application acceptance test. Actual host install, socket authentication,
Bridge recreation and a safe production release require independent operator
verification. This source PR is not a deployed Bridge upgrade or PR42 deployment.
