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

The scheduler opens the pool listeners in the installation's organization runner
group. In **Manage repository access**, add the private repositories that may
use these pools. Existing host enrollments survive a scheduler update. See the
[NAS upgrade and verification procedure](REPOSITORIES.md).

### Install and manage a worker

Open the dashboard at an address reachable from the worker. Under **Install a
worker**, select **macOS & Linux** or **Windows** and copy the command. Open a
terminal as the CI account on Apple Silicon macOS or Ubuntu 24.04 x64, or
elevated PowerShell on Windows x64. Change to the folder where you want to keep
the worker and run the command. The script creates an `ospl-worker` subfolder,
downloads and extracts the ZIP there, deletes the ZIP, then runs the installer.
Enter the dashboard login when prompted, then the worker name and slot count.
The extracted binary and credentials stay in the folder even if installation
fails. Use an HTTPS dashboard address when connecting across an untrusted
network.

Ubuntu installs systemd services with sudo and runs the slots as the invoking
account. On macOS the slots start at login. Windows slots start at boot.

The scheduler expects the current database schema. Deployments with an older
schema must migrate it separately before starting this release.

For an existing Python installation, wait for jobs to finish, uninstall with its
original launcher, then run the dashboard install command to enroll again. If a
registration remains offline after removal, retire it in **Worker setup**. Keep
the enrollment ZIP private. Only host-specific credentials are needed after
installation.

From the `ospl-worker` subfolder, use `.\ospl-worker.exe status` on Windows or
`./ospl-worker status` on macOS and Linux. To retry an interrupted installation
use `install` in place of `status`. Keep the folder private because it contains
the enrollment key.

| Command        | Behavior                                                                                                                                                      |
| -------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `install`      | Enroll, provision slots, register services and confirm fresh heartbeats.                                                                                      |
| `status`       | Show each local service state and whether its slot holds a lease.                                                                                             |
| `start`        | Start stopped slots immediately. Running slots continue serving jobs.                                                                                         |
| `stop`         | Stop services only when every slot is idle. Autostart remains enabled.                                                                                        |
| `stop --force` | Stop the services and terminate their active runners and child processes.                                                                                     |
| `update`       | Get the matching binary and host configuration from the scheduler, restart and verify. Retry busy hosts when idle, or use `--force` to terminate active jobs. |
| `uninstall`    | Stop services, remove local worker files and retire the host registration.                                                                                    |

To update the available worker version, first pull the scheduler image on the
NAS with `docker compose up -d --pull always`. Each image contains the three
CI-built worker binaries from the same revision.

The bundle uses the worker-facing NAS hostname saved during registration and
port 8443. For a different published worker port set `WORKER_PORT` in Compose.
The default cache URL is HTTP on the same hostname at port 5000. Override it
with `CUSTOM_ACTIONS_RESULTS_URL` in Compose when the cache runs elsewhere. The
bootstrap command downloads a fresh bundle each time it runs.

Check pool readiness with `docker compose exec scheduler /scheduler ready`.
Before cutting over production, run **Qualify self-hosted workers** once per
pool from a revision that targets the scale-set names. Jobs targeting
`ospl-windows-x64`, `ospl-macos-arm64` and `ospl-linux-x64` use the scheduler.
Each available slot reports to the NAS, which prefers free slot 1 across
eligible machines before slot 2, then selects the least occupied host and breaks
ties by prior placement. A job waits when all eligible slots are busy.

## Operation

Each scheduled job receives a fresh runner execution directory. Its checkout,
`_work` tree, temporary files and slot-managed local caches are removed after
the listener exits, before the slot accepts more work. Remote Actions cache
entries remain on the NAS. The host retains its installed tools, runner package,
supervisor and connection credentials. An upgraded supervisor reclaims the
previous slot-local work and cache directories on its first idle startup. The
job hooks empty the checkout while preserving its directory, because the hook
shell can have that directory open on Windows. Cleanup failures identify the
affected entry and fail the job rather than leaving stale contents behind.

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
