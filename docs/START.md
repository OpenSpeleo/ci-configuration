# Start the scheduler

Copy [compose.yaml](../compose.yaml) to the NAS. From its folder run:

```sh
docker compose up -d --pull always
```

Compose pulls `ghcr.io/openspeleo/ci-configuration:latest`. The only mount is
the named state volume. The dashboard login is written directly in the Compose
file. Set a private password in the file before starting the service. Open
`http://<NAS-IP>:8090` from your LAN. Workers connect over mutual TLS on port
8443 after GitHub setup.

## Connect GitHub

1. Open the dashboard, sign in and click **Connect GitHub**. The scheduler uses
   the dashboard hostname for the worker TLS certificate. If accessing the UI
   through a localhost tunnel, expand **Worker connection address** and enter
   the NAS address the physical workers will use.
2. Select **Continue to GitHub**, create the proposed App and install it for the
   selected organization. GitHub returns the app key directly to the scheduler.
   The scheduler looks up the installation ID itself. You can resume an
   interrupted installation from the dashboard. The browser must be signed in
   with an account allowed to register and install apps for the selected
   organization.

## Activate scheduler placement

The scheduler opens both listeners in the installation's organization runner
group. In **Manage repository access**, add the private repositories that may
use these pools. Existing host enrollments survive a scheduler update. See the
[NAS upgrade and verification procedure](REPOSITORIES.md).

Choose **Download macOS Runner** or **Download Windows Runner** to download the
ZIP immediately. Extract it on the worker and launch it as the CI account. On
macOS run `bash start.sh`. On Windows right-click `start.cmd` and select **Run
as administrator** under the CI account. The launcher asks for a unique machine
name and the number of processes. Press Enter at the process prompt to use two.
Each process serves one job at a time. Setup starts the scheduled tasks and
waits for each slot to receive a fresh acknowledgement from the NAS. If startup
fails, the window shows the task result and the latest error from the slot’s
`agent.log`. Each ZIP contains its client credentials, installer, runner
supervisor and deployment addresses. The launcher provisions the requested slots
in per-account directories, starts them, and installs a macOS LaunchAgent for
each slot at login. Windows slots run in a background session at system startup,
before sign-in. Windows installation and updates enable the machine-wide Win32
long-path setting before launching the workers. Windows jobs use short per-slot
paths under `%USERPROFILE%\.ospl-jobs` for checkouts, build outputs, and
temporary caches. The worker clears the slot workspace between jobs. Use the
provisioned Python and build tools already installed on the workers.

For a previous manual removal, wait for the heartbeat to expire (30 seconds). In
**Worker setup**, click **Remove offline registration** for the old machine
name. This clears its saved name, hardware binding, and ownership claim on the
NAS. Run the platform installer again to enroll it using the same name.

### Update an installed worker

Pull the scheduler image on the NAS with `docker compose up -d --pull always`.
Run the launcher as the original CI user, using an elevated PowerShell on
Windows:

- macOS: `./start.sh update`
- Windows: `.\start.cmd update`

Append `--force` to either update command to stop active jobs and replace the
worker immediately. To stop all slots and their active jobs on this machine
without updating, run `./start.sh shutdown` on macOS or `.\start.cmd shutdown`
on Windows. Shutdown works offline and keeps registration and autostart. Slots
start again at the next macOS login or Windows boot.

### Uninstall the runners on one machine

Run `.\start.cmd uninstall` in elevated PowerShell on Windows or
`./start.sh uninstall` on macOS as the CI account. The command immediately stops
the account's OpenSpeleo slot services and their job processes. It unregisters
startup tasks or LaunchAgents, retires the host names on the NAS, and removes
installed bundles, host keys, claims, slot logs, job trees and interrupted
replacement directories. Running jobs are interrupted. Uninstall does not prompt
for a machine name or start a replacement.

Deploy the scheduler with the host deregistration endpoint before uninstalling.
A worker can retire only its own registration using its client certificate, or
its original platform enrollment kit and secret host claim. The scheduler
revokes the old identity and releases capacity even if an interrupted job left a
reservation. GitHub job history and machine-wide build tools are retained. If
the NAS is unavailable or rejects deregistration, the command completes local
removal, exits with an error, and identifies registrations to check under
**Worker setup**. Keep a generic platform ZIP to enroll again with a fresh
identity. A personalized ZIP must be downloaded again after uninstall.

For an older installation, save the current
[macOS launcher](https://raw.githubusercontent.com/OpenSpeleo/ci-configuration/master/scripts/start.sh)
or
[Windows launcher](https://raw.githubusercontent.com/OpenSpeleo/ci-configuration/master/scripts/start.cmd)
once in a writable folder. On macOS, use `chmod +x start.sh` once after
downloading. A standalone launcher retrieves its verified updater on first use.
Subsequent updates refresh the launcher and updater from the scheduler.

Update discovers the worker installations for the CI account and pauses
scheduling after their jobs finish. If a job is busy, retry after it finishes.
The updater unregisters the scheduled tasks or LaunchAgents, replaces the worker
directories, then installs a single machine with the selected name and process
count. It waits for fresh heartbeats before retiring the other scheduler
registrations and deleting the old directories. Machine-wide build tools and job
history are preserved. Enrollment binds each macOS hardware identity or Windows
installation to one scheduler name. Windows combines its installation
MachineGuid with the firmware UUID so PCs with the same firmware UUID can enroll
independently. If legacy names coexist, the updater prefers the single locally
claimed name or the single custom name over historical defaults. If neither is
unique, it asks which name to keep before making changes.

The bundle uses the worker-facing NAS hostname saved during registration and
port 8443. For a different published worker port set `WORKER_PORT` in Compose.
The default cache URL is HTTP on the same hostname at port 5000. Override it
with `CUSTOM_ACTIONS_RESULTS_URL` in Compose when the cache runs elsewhere.
Download fresh bundles after changing either address.

Check pool readiness with `docker compose exec scheduler /scheduler ready`.
Before cutting over production, run **Qualify self-hosted workers** once per
pool from a revision that targets the scale-set names. Jobs targeting
`ospl-windows-x64` and `ospl-macos-arm64` use the scheduler. Each available slot
reports to the NAS, which prefers free slot 1 across eligible machines before
slot 2, then selects the least occupied host and breaks ties by prior placement.
A job waits when all eligible slots are busy.

## Operation

Each scheduled job receives a fresh runner execution directory. Its checkout,
`_work` tree, temporary files and slot-managed local caches are removed after
the listener exits, before the slot accepts more work. Remote Actions cache
entries remain on the NAS. The host retains its installed tools, runner package,
supervisor and connection credentials. An upgraded supervisor reclaims the
previous slot-local work and cache directories on its first idle startup.

The named Docker volume holds slot reservations across container restarts. Each
native supervisor keeps a local lease marker while its runner executes. If the
supervisor exits unexpectedly, inspect the slot’s listener and worker processes
and GitHub job status. Once the job and all post-actions have ended, clear the
stale `.scheduler-lease` in that slot and restart its supervisor. Wait for
active jobs to finish before changing slot identities or removing hosts.

Each supervisor runs under the CI login account. Limit this deployment to
trusted workflows. The design describes separate supervisor credentials,
automatic crash adoption and drain controls as subsequent operational work.

## Live dashboard

Open `http://<NAS-IP>:8090` in your browser and sign in with
`DASHBOARD_USERNAME` and `DASHBOARD_PASSWORD`. Browser sign-in lasts 30 days and
survives container updates through the state volume. Signing out revokes that
browser session. The activity panel refreshes every three seconds. For each
connected scale set it shows GitHub's running count, assigned jobs waiting for a
runner, and available requests. Queue and Currently running show GitHub Actions
jobs across repositories accessible to the installation, including GitHub-hosted
jobs. Each row links to the job on GitHub. Running jobs show the assigned
runner. Recent completions includes every outcome and uses the browser’s local
timezone. Grant the app **Repository permissions → Actions → Read-only** and
approve that permission on its organization installation. Failed API reads are
visible on the dashboard.

Queued and running jobs refresh independently of history scans. With three
active workflows, the scheduler polls their jobs about every six seconds.
Machine job counts use the same runner assignments as Currently running.
Connected machines shows each machine’s last heartbeat and the number of slots
seen within the past 30 seconds. Disconnected machines keep their last
heartbeat. Worker commit links to the ci-configuration commit installed on each
live worker. Distinct commits appear together during an update. Older workers
show Unknown until updated. Completion history retains seven days, displaying
the latest 25 attempts.

For HTTPS, point the NAS reverse proxy at the dashboard on port 8090. Private
keys live in the scheduler state volume. Preserve that volume when upgrading so
existing workers keep trusting the CA.
