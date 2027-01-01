# Generic CI-backed release mode

This is an opt-in extension of the existing four Bridge release tools. No new
VPS controller, socket, arbitrary root command, application registry, or recurring
Bridge enrollment. Existing zero-argument Games, Split, Wedding and terminal
operations are unchanged. The Bridge delegates to a repository's already
authorized GitHub Actions production deployment workflow. GitHub controls the
repository and production environment permissions, not a caller-supplied path.

## Independent operator setup (once)

The mode remains disabled without both an independently supplied
`CREW_GENERIC_RELEASE_OWNER` in the Bridge Compose environment and a dedicated
fine-grained GitHub credential in the existing read-only
`/run/crew-secrets/release_github_token` mount. The administrator—not the Bridge
or the chat agent—chooses repositories accessible to this credential. Minimum
required access: read contents/metadata, Actions read/write for dispatch,
deployments read, and read access to production environment metadata. Do not
broaden existing development tokens, grant host SSH access, or change the
maintenance-only terminal restrictions. Existing GitHub production protections
must remain enabled; if they need independent approval, the Bridge does not
bypass it.

Use a reviewed, merged Bridge release and the existing administrator-maintained
installation procedure. Do not activate the mode merely by merging this source
PR. No changes to Developer BOX are needed.

## Repository contract

A repository must already be authorized by the GitHub credential, have protected
`main`, and an operator-reviewed production environment and workflows:

* `.github/workflows/release-qualification.yml`: push to main, job
  `release-qualification`, green for the exact merged revision. A job can verify
  a retained, exact-source qualification receipt rather than rerun expensive
  accepted tests.
* `.github/workflows/production-release.yml`: enabled, workflow_dispatch inputs
  `revision` and `release_id`, run-name `CREW release ${{ inputs.release_id }}`,
  production environment. Before using deployment credentials or changing
  production it must reject any mismatch between the requested revision and
  github.sha, recheck the exact successful qualification, and use only the
  authorized release artifact. This also closes the race between plan creation
  and dispatch on main. Protect both workflow files through the repository's
  normal review policy.
* The existing workflow must stage, retain a verified rollback, activate, check
  health and roll back on failure or report failure for operator reconciliation.
  The Bridge does not infer backup/rollback success from a green CI check.
  The workflow must publish GitHub production deployment status for the exact
  SHA, linked to that run. Do not configure a workflow to run arbitrary
  caller-provided shell or to publish success before live verification.

A repository missing this contract fails closed. This mode cannot deploy an
unmanaged legacy service that has no authorized CI/CD pathway; such a service's
independent owner must first establish the supported pathway. The Bridge does not
provision deployment credentials, modify an environment, or authorize itself.

## Normal release

1. Develop/test and merge with Developer BOX and GitHub as usual.
2. `crew_release_plan(repository="owner/repository")` returns the exact main
   revision, successful qualification run, workflow blob identities, production
   environment and plan SHA-256 digest. No production change.
3. Show this plan and its effects for explicit chat review. On that approval,
   `crew_release_execute(repository="owner/repository", plan_digest="...")`.
   The plan is revalidated before dispatch. The durable journal consumes one
   request per repository/revision. GitHub's own protected environment and
   access policy apply independently.
4. `crew_release_status(repository="owner/repository", revision="...")` correlates
   the exact workflow run and production deployment receipt. A dispatch or green
   workflow without matching deployment evidence is not a successful release.
   Retain the journal in the existing audit volume. On uncertain or failed
   dispatch, reconcile the exact run and production state; never automatically
   replay or delete the journal or rollback evidence.

For already-configured projects this needs no new Bridge registration or controller.
Production deployment and rollback are still the responsibility of the independently
authorized workflow. The default mode, absent generic arguments, remains exactly
the existing fixed release route.
