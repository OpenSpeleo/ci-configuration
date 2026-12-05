# Native runner scheduler

## Outcome and routing contract

A burst of two jobs for a platform should use two healthy, empty physical
machines before either machine starts a second job. Spare slots on a single
machine can handle both jobs if its peer is unavailable. The operator sets the
maximum simultaneous jobs for each machine to fit its RAM and scratch disk.
Placement uses occupied build slots as the definition of load. Counting launches
immediately makes burst placement predictable even before a compiler starts.

| Workflow target    | Execution                       | Initial consumers                                                |
| ------------------ | ------------------------------- | ---------------------------------------------------------------- |
| `ospl-windows-x64` | Native Windows x64 with MSVC    | Monorepo, Desktop, StrataCore, Windows release and qualification |
| `ospl-macos-arm64` | Native Apple Silicon with Xcode | Monorepo, Desktop, StrataCore and qualification                  |

The NAS runs one scheduler container. Each native host runs one agent with one
or more provisioned slots. GitHub owns the job queue, dependencies, secrets,
cancellation and logs. The controller sees demand and chooses where to launch a
runner. The runner connects directly to GitHub and executes one job. All
workflow steps, cache post-actions and artifact uploads use the ordinary runner
protocol. Linux, Android and Finder-dependent release jobs retain their hosted
routes. A workflow needs only its usual job and the pool name.

## Components and connections

1. **GitHub listener.** The Python listener implements GitHub’s scale-set
   protocol. Create or look up each named scale set in the configured runner
   group. Open a message session per set, acquire available requests and consume
   assigned-job statistics plus start and completion events. Reconnect with
   backoff and jitter. Keep the scale set across process restarts. Scope the
   group to approved consuming repositories. GitHub’s reference implementation
   documents the API calls.
   [Scale-set client](https://github.com/actions/scaleset)
2. **Placement controller.** A single writer owns desired capacity, observed
   runners, host inventory and reservations in SQLite on a local NAS volume.
   Separate this volume from cache storage and eviction. Reconcile on demand
   changes, host reports, runner exit, timeout and a periodic timer. A full pool
   keeps its excess work queued at GitHub.
3. **Native agent.** A Windows service or macOS launchd service makes outbound
   HTTPS requests to the controller. It reports its stable host ID, boot ID,
   platform, slot inventory, disk headroom, running lease IDs and child states.
   It accepts a typed launch request for a preconfigured slot, starts the
   FalconDev listener with single-job JIT configuration, and reports process
   exit after post-actions finish. Use the runner account and its provisioned
   PATH. The Windows service starts at boot. On a Mac using user-level Nix
   configuration, install a LaunchAgent and enable the CI account login required
   to start it.
4. **NAS cache.** Use the existing separate cache Compose service. A worker
   contacts its configured LAN endpoint directly. Build logs and artifacts
   continue through the product's existing GitHub Actions integrations.

The controller makes outbound HTTPS connections to GitHub. Only the agent API
requires a LAN listener. Authenticate each host with its own client certificate,
map its identity to a configured host and pool, and store the GitHub-generated
app key in the controller’s private state. Give the App the permissions for its
registration scope. Limit launch payloads to a lease, slot and short-lived JIT
configuration. Exclude credentials and encoded configs from logs, persisted
events and process diagnostics. The agent supervisor owns credentials under an
OS identity separate from the job account. Native machines handling signing
remain restricted to trusted workflows. Slot isolation protects concurrent build
state; the host OS and its privileges are shared.

## Reservation and placement

Each configured host has a stable ID, pool, capacity and optional drain state.
Each slot has a unique root, cache directory and sccache port on its host. A
transaction counts reservations, launches, executing jobs and finishing jobs as
occupied. Filter candidates by pool, recent heartbeat, sufficient scratch space,
enabled state and a free healthy slot. Rank the eligible hosts by occupied slots
divided by configured capacity, then oldest last placement, then stable host ID.
Reserve one slot and update the host's last-placement sequence before evaluating
the next launch. Warm files on a busy host do not outweigh an idle peer.

For example, with two slots on each of M1 and M2 in the same pool and an initial
tie resolved to M1, three simultaneous jobs reserve M1, M2, then M1. A Windows
request considers only hosts in the Windows pool. A second pool on a physical
machine must share the same physical capacity accounting before it can be
enabled.

Reconcile the latest assigned demand against runners that can still satisfy it.
Count an available reservation or listener once, and count its running job once
through completion. Exclude finishing runners from capacity available for new
demand while retaining their physical slot until process exit. Bound launches by
both demand and eligible physical capacity. Treat job-to-runner identity as
known only after GitHub reports the assignment. GitHub may hand either waiting
job to either online runner in the same scale set.

## Host protocol and durable state

| Operation                              | Controller behavior                                                                           |
| -------------------------------------- | --------------------------------------------------------------------------------------------- |
| Agent reports inventory and heartbeats | Authenticate host, record boot ID and observed leases, reconcile missing children             |
| Agent polls for work                   | Return its pending reservation with slot ID, generation, deadline and launch configuration    |
| Agent acknowledges launch              | Match host, boot, lease and generation; record child identity                                 |
| Agent reports exit                     | Record exit code and post-action outcome, release slot after local cleanup, reconsider demand |
| Operator drains a host                 | Stop issuing leases immediately, expose remaining jobs and mark drained at zero children      |

Store hosts, slots, leases, demand snapshots and a placement sequence. Enforce
one active lease per physical slot and unique runner names per launch. Persist
the lease before generating JIT config; derive its runner name from the lease.
If registration succeeds but delivery is uncertain, reconcile that identity with
GitHub and the agent before generating another. Use a host-local lock and lease
journal across service restarts. Duplicate launch messages acknowledge the same
process. Expired or superseded generations cannot start work. A pending JIT
payload may remain briefly in controller memory for redelivery; after a restart
revoke an unused registration and issue a fresh lease only after reconciling
both sides.

## Failure and recovery

- **Controller restart.** Recover reservations from SQLite, reconnect both
  listeners, refresh GitHub demand and request fresh host inventories before
  issuing replacement leases. Children continue running during the outage.
- **Host loss.** Exclude a stale host from placement. Preserve ownership of an
  uncertain running child until the agent returns or its termination is
  confirmed. A healthy peer can serve new demand up to its configured capacity.
  Let GitHub report the interrupted job outcome; retry according to the
  consuming workflow's policy.
- **Cancellation.** A falling demand snapshot can withdraw an unlaunched
  reservation. Retire an idle excess runner only after coordinating with GitHub
  and confirming it has acquired no job. Let the runner process cancellation for
  executing jobs. Bound idle listener lifetime and reconcile late events.
- **Launch or cleanup failure.** Record the error against its slot. Apply
  bounded backoff for transient starts and quarantine a slot whose cleanup or
  disk check fails. Alert when a pool has demand but zero usable slots.
- **Maintenance.** Drain a host, wait for children including post-actions,
  update its pinned native package or tools, run preflight, then resume. Stop
  issuing launches on controller shutdown. A controller restart must not
  terminate jobs on the native hosts.

## Build and acceptance sequence

1. **Prove native JIT compatibility.** Register a test scale set and run one job
   each with the pinned FalconDev Windows and ARM64 packages. Verify the
   runner-reported OS, architecture, LAN results endpoint, cache save/restore,
   artifact download from a hosted job and single-job exit. This is the first
   implementation gate because the cache depends on that runner fork.
2. **Implement the placement core.** Use deterministic time and transactional
   storage. Exercise simultaneous demand, heterogeneous capacities, equal-load
   ties, wrong platform, full disk, draining, duplicates and restart during
   reservation. Assert the physical host sequence for the burst example.
3. **Implement the native agent.** Package Windows and ARM64 binaries and
   autostart definitions. Exercise launch deduplication, process adoption,
   credential separation, restart, cancellation, cleanup and disk quarantine on
   real machines. Verify independent Cargo, Rustup, Bun, sccache and checkout
   state with two concurrent jobs.
4. **Integrate the controller.** Deliver a container image and Compose service,
   persistent database and generated identities, health/readiness endpoints and
   an authenticated host-status view. Emit structured events with pool, host,
   slot, lease, GitHub job identity when available, and exit outcome. Report
   queued demand, occupied slots per host, heartbeat age, time to first start
   and launch failures. Replay duplicate and out-of-order messages across a
   restart and verify that one slot never acquires two children.
5. **Qualify the fleet.** Dispatch concurrent jobs to the same platform, confirm
   distribution from the GitHub runner names and controller events, and repeat
   with one host drained. Restart the NAS controller with a build in progress.
   Verify the original build completes including cache and artifact post-actions
   and the next job uses a healthy slot.

## Cutover and rollback

1. Before pushing the consumer routing change, set the repository variables
   `CI_WINDOWS_USE_GITHUB_HOSTED` and `CI_MACOS_USE_GITHUB_HOSTED` to `true`.
   Set `CI_CACHE_RESULTS_URL` to the deployed `CACHE_BASE_URL`, including its
   trailing slash. See [cache deployment](WORKERS.md#nas-deployment).
2. After the controller and agent have passed the implementation gates, deploy
   the controller on the NAS. Configure the GitHub App, runner group and the two
   pool names in the routing table. Provision host tools and independent slots
   using [the worker guide](WORKERS.md). Assign unique roots and ports even
   while persistent services and a canary agent coexist.
3. Dispatch **Qualify self-hosted workers** from the updated workflow ref for
   each platform. That workflow always selects the scheduled pool. Verify a
   second-run restore and the burst distribution before switching production.
4. Set the qualified platform's hosted override to `false`. Observe a normal CI
   run through post-actions. Drain the previous persistent workers before
   retiring them. Keep the hosted macOS signing/packaging route.
5. For rollback, set the affected platform's hosted override to `true`. Dispatch
   fresh runs for queued work that needs to move; already scheduled jobs retain
   their destination. Drain scheduled slots after current jobs finish. To return
   to persistent native workers, restore the former workflow selectors on a
   branch and qualify that route first.
