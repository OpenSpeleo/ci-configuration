# Start the scheduler

Copy [compose.yaml](../compose.yaml) to the NAS. From its folder run:

```sh
docker compose up -d --pull always
```

Compose pulls `ghcr.io/openspeleo/ci-configuration:latest`. The only mount is
the named state volume. The dashboard login is written directly in the Compose
file. Set a private password in the file before starting the service. Open
`http://<NAS-IP>:8090` from your LAN. Workers connect over mutual TLS on port
9444 after GitHub setup.

## Connect GitHub

1. Open the dashboard, sign in and click **Connect GitHub**. The scheduler uses
   the dashboard hostname for the worker TLS certificate. If accessing the UI
   through a localhost tunnel, expand **Worker connection address** and enter
   the NAS address the physical workers will use.
2. Select **Continue to GitHub**, create the proposed OpenSpeleo app and install
   it for the **OpenSpeleo organization**. GitHub returns the app key directly
   to the scheduler. The scheduler looks up the installation ID itself. You can
   resume an interrupted installation from the dashboard. The browser must be
   signed in with an account allowed to register and install apps for
   OpenSpeleo.

The dashboard reads OpenSpeleo organization runner registrations every 30
seconds and shows runners with the `self-hosted` label. Register or remove them
in GitHub as usual. For an existing GitHub App, set **Organization permissions →
Self-hosted runners → Read-only**, then approve the permission change in the
organization installation settings. Monitoring requires only the GitHub
connection.

## Optional native worker setup for scheduler placement

1. Under **Worker credentials**, download the ZIP for each physical host and
   extract it on that host. It contains its client certificate, private key and
   the server CA. The default inventory gives two slots each to `mac-1`,
   `windows-1`, and `windows-2`. Slots show configured capacity; a heartbeat
   confirms a worker is online. Each machine uses its own bundle. Re-download a
   host bundle to renew its certificate before the annual expiry.
2. Prepare each native slot with the
   [worker installer](WORKERS.md#prepare-each-native-instance). Use its own
   runner directory and sccache port. Start one polling process per slot under
   the provisioned runner account. For example, on a Mac:

   ```sh
   python3 scripts/run-scheduled-slot.py --root /Users/ci/runner-1 --slot 1 \
     --url https://nas.example:9444 --ca /Users/ci/tls/server-ca.pem \
     --cert /Users/ci/tls/host.pem --key /Users/ci/tls/host-key.pem
   ```

   On Windows use the same arguments in PowerShell with the host’s actual paths:

   ```powershell
   python3 scripts/run-scheduled-slot.py --root C:\ospl-runners\slot-1 --slot 1 --url https://nas.example:9444 --ca C:\ospl-tls\server-ca.pem --cert C:\ospl-tls\host.pem --key C:\ospl-tls\host-key.pem
   ```

3. Check readiness and dispatch **Qualify self-hosted workers** for each pool
   before enabling its production route:

   ```sh
   docker compose exec scheduler /scheduler ready && echo "Pools ready"
   ```

   Readiness requires an active GitHub session and a recent host report per
   configured pool. Check the actual qualification job for build tool, cache and
   artifact behavior. Follow the
   [cutover procedure](SCHEDULER.md#cutover-and-rollback) for repository
   variables and hosted fallback.

## Operation

The named Docker volume holds slot reservations across container restarts. Each
native supervisor keeps a local lease marker while its runner executes. If the
supervisor exits unexpectedly, inspect the slot’s listener and worker processes
and GitHub job status. Once the job and all post-actions have ended, clear the
stale `.scheduler-lease` in that slot and restart its supervisor. Wait for
active jobs to finish before changing slot identities or removing hosts.

This initial supervisor runs foreground under the same account as its jobs.
Limit this deployment to trusted workflows. The design describes separate
supervisor credentials, service installers, automatic crash adoption and drain
controls as subsequent operational work.

## Live dashboard

Open `http://<NAS-IP>:8090` in your browser and sign in with
`DASHBOARD_USERNAME` and `DASHBOARD_PASSWORD`. Browser sign-in lasts 30 days and
survives container updates through the state volume. Signing out revokes that
browser session. The read-only dashboard refreshes every three seconds. For each
connected scale set it shows GitHub's running count, assigned jobs waiting for a
runner, and available requests. Job lists show observed requests, names, host
assignment when known, workflow run links and recent completion results. Totals
come from GitHub's scale-set statistics and can include jobs whose detail events
were missed. The runner table shows the name, OS, labels and online, busy or
offline status reported by GitHub. Completion history retains seven days,
displaying the latest 25 attempts.

For HTTPS, point the NAS reverse proxy at the dashboard on port 8090. Private
keys live in the scheduler state volume. Preserve that volume when upgrading so
existing workers keep trusting the CA.
