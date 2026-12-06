# Repository access and native placement

The scheduler binds to the organization in its GitHub App installation. One
organization runner group has selected repository access. Each native platform
has a scale set and all enrolled hosts for that platform share its requests.
GitHub matches jobs. The assigned runner name and group ID on the GitHub job
identify actual placement. A heartbeat establishes that a supervisor can reach
the NAS. A connected pool also has a GitHub listener. A slot advertises
availability after cleanup and the free-space check.

## Upgrade an existing installation

1. From the NAS Compose directory, record the running scheduler image digest and
   its publication revision, the state volume name, and the worker commits shown
   in the dashboard. Take a consistent private backup of the named volume,
   including the identity directory, database journals and dashboard sessions.
   Use the actual persisted placement URL. Record current queue, acquired work,
   active runner names, job links and which hosts have available slots. Keep a
   known-good job from the existing repository on each platform.
2. Publish the reviewed scheduler commit using the existing image workflow.
   After publication, run `docker compose up -d --pull always` with the same
   Compose project. Confirm the image digest, existing browser session, worker
   registrations, reservations and downloads. Existing repository listeners
   start in their original scope. No worker re-enrollment is part of this
   migration. If the new image fails to reconnect a legacy listener, keep the
   original placement and use the previously recorded image digest in a Compose
   override. Recreate only the scheduler service using the original project and
   named volume. Use this image rollback before the first set is parked. After
   placement changes, use the pool rollback below.

3. In **Manage repository access**, follow the App settings link. Request
   organization **Self-hosted runners: Read and write**, repository **Actions:
   Read-only** and **Metadata: Read-only**. Keep repository **Administration:
   Read and write** for legacy registration and rollback. An organization owner
   approves the new permissions on the installation. The scheduler verifies the
   installation and group through GitHub, then grants the repository from the
   persisted URL first. Fresh installations select an organization during setup
   and start with an empty group.
4. Switch one pool during a quiet period. **Drain and switch to organization
   placement** checks registration and provisions a standby set. Preflight
   failures leave existing placement selected. If the group policy restricts
   workflows, names conflict, or registration fails, capture the operation,
   status, and request ID when supplied. Keep production in its prior scope. Its
   existing per-platform hosted override can temporarily serve new jobs.
5. While draining, old leases continue through job completion and post-actions.
   Observe outstanding requests before switching. A waiting job bound to its old
   selection can require a fresh dispatch. Record its workflow, ref, inputs and
   attempt, confirm it has no acquired runner or active lease, then cancel and
   dispatch again. Wait for GitHub demand and the local leases to clear. The
   scheduler parks the drained set by changing its name and label, then
   activates the target set under the public name. A failed or interrupted
   rename resumes against the saved set ID.
6. Run the existing repository's trusted qualification on that platform. Inspect
   the GitHub job's runner name, runner_group_id and completion. Match the
   runner to its host and slot. Inspect its cache statistics and its GitHub
   artifact from a hosted consumer. Repeat on the other pool. Keep both parked
   legacy sets and the registration permission until rollback is released.
7. Activate host tool changes under the real CI identities. On Windows run the
   central elevated provisioner with the CI account selected. Exercise the
   limited S4U task after it obtains a new logon token. On the Mac activate the
   runner profile and check the actual LaunchAgent environment. Apply a normal
   idle worker update if new job-environment mappings are needed. Preserve the
   original enrollment and existing slot roots.

### Capture the pre-upgrade placement

Run this from the original Compose directory. It reads only the placement URL,
published worker revision, reservations and scheduler job observations. Save the
output with the run links for the cutover.

```sh
docker inspect "$(docker compose ps -q scheduler)" --format '{{.Image}}'
docker compose exec -T scheduler python - <<'PYTHON'
import json
import sqlite3
from pathlib import Path

config = Path("/etc/ospl/scheduler.json")
if not config.exists():
    config = Path("/var/lib/ospl/identity/scheduler.json")
print("Placement", json.loads(config.read_text()).get("github_url"))
print("Packaged worker", Path("/app/scripts/worker-commit").read_text().strip())
db = sqlite3.connect("file:/var/lib/ospl/scheduler.db?mode=ro", uri=True)
db.row_factory = sqlite3.Row
for query in (
    "SELECT host,slot,pool,seen,available,lease,confirmed,finishing,worker_commit FROM slots",
    "SELECT pool,request,repo,run,runner,phase,updated FROM jobs WHERE phase<3",
):
    print(json.dumps([dict(row) for row in db.execute(query)]))
PYTHON
```

The older scheduler recorded availability events but discarded acquisition
responses. Treat pre-upgrade acquisitions without a matching assignment as
unknown and compare them to GitHub before redispatching.

## Verification and rollback

Use the new repository as a controlled second tenant before routing production.
Add it in the dashboard and check the original repository remains enabled.
Dispatch trusted jobs to both pool names. Save job URLs, assigned runner/group,
recursive checkout result, cache hit/restore and artifact IDs and digests.
Overlap work from both repositories. Exercise both Windows hosts. Start a
controlled acquired job, record its state, remove the repository with the
confirmation page, and observe its job and post-actions through completion.
Dispatch a fresh job while access is revoked, verify that other eligible work
still runs on the pool, check GitHub shows the test waiting for an eligible
runner, and cancel it. Re-add the repository before enabling production routing.

If placement needs reverting, set the product's independent hosted override for
the affected platform and dispatch a fresh run. Reverting just FrameForge does
not require changing TitanMesh or NAS placement. To revert the entire pool,
choose legacy placement. This restores repository-scoped eligibility for the
original private repository, independently of group selection. The scheduler
checks its immutable repository and organization IDs, App access, repository
registration and the saved set. It drains and parks the source set and requires
zero post-rename demand and local leases before assigning the destination its
slots. If GitHub denies source registration or cannot confirm parking, use the
affected product's hosted override and retain the source placement for recovery.
Cancel a pending drain in the dashboard before the destination takes over. The
parked legacy set is reusable until retired at GitHub. Retire it only after
qualification on both platforms. Keep state current during rollback. Restoring
an old database during active work can replay reservations.

For a pool showing **Connecting**, open **Manage repository access** and inspect
the listener error and verified group. Compare installation approval, the target
URL, group policy, and actual machine availability before updating workers. When
a token expires or GitHub rate-limits the installation, the UI retains its last
verified selection. Group membership, installation visibility, and organization
job observation are independent.

## Onboard the next private repository

1. Give the fleet App access to the trusted private organization repository.
2. Open **Manage repository access**, find it, choose **Add repository**, and
   confirm GitHub access on the enabled row.
3. Route trusted native jobs to `ospl-macos-arm64` and `ospl-windows-x64`,
   keeping a per-platform hosted fallback.
4. Verify a completed job and its assigned runner and group on each platform.
