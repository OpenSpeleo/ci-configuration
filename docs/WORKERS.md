# Native worker provisioning

Windows x64 and Apple Silicon CI use the native archives from
[FalconDev's runner releases](https://github.com/falcondev-oss/github-actions-runner/releases).
The runner reads `CUSTOM_ACTIONS_RESULTS_URL` from its service environment. Each
product qualifies its packaging workflow under the actual service identity. Some
macOS DMG tools use Finder in an interactive session.

## NAS deployment

Copy
[the cache environment template](../docker/actions-cache-server/.env.example) to
a private `.env` beside the cache Compose file on the NAS. Set
`CACHE_BIND_ADDRESS` to the NAS IPv4 address reachable from the runners. Compose
uses it to bind both ports and expand the template's `CACHE_BASE_URL` and
`DASHBOARD_PUBLIC_URL`. Set `CACHE_DATA_DIR` to the SSD directory and
`DASHBOARD_ADMIN_PASSWORD` to the cache dashboard password.

From the cache deployment directory:

```sh
docker compose config --quiet
docker compose up -d
curl --fail "http://$(docker compose port cache-server 3000)/health"
```

Use the same complete cache URL, including its trailing slash, for the cache
server's `CACHE_BASE_URL` and the scheduler's worker cache URL. Provisioning
sets `CUSTOM_ACTIONS_RESULTS_URL` on the native runner. Products select their
cache transport using `runner.environment`.

Keep real addresses in deployment configuration. Existing installations using
the same endpoint can keep their private Compose and runner environment files.

Compose pulls the cache server’s `latest` tag. Use a Docker-capable NAS and a
local SSD directory writable by the container. SQLite and payloads share the
persistent data mount; this is a single-server cache. Allocate 500 GB, with the
configured 150 GiB finalized-payload budget and stale entry eviction. Temporary
uploads and merged files need additional space. Exclude this directory from NAS
snapshots, recycling, and cloud backup.

Monitor physical free space independently and alert below 20% free. The explicit
byte budget overrides the server's percentage-based eviction setting. Inspect
`/metrics` for cache hits, uploads, and finalized storage. Probe `/health` from
outside the container: its image has no shell. Keep the service reachable on the
CI LAN and permit outbound access for GitHub token-key discovery.

## Native Windows x64 host

On each Windows runner machine, open x64 Administrator PowerShell in the
repository checkout and provision the host tools:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\setup-windows-runner.ps1
```

Drain jobs before provisioning. The script installs the MSVC/Windows SDK and
LLVM toolchains, parser tools, Azure CLI, WebView2, NSIS and WiX. It adds the
x86/x64 C++ ATL component to existing Build Tools installations and verifies
that the x64 linker can find `atls.lib` on its library search path. It publishes
the tools and a checksum-verified `rustup-init.exe` on the machine PATH. Each
job installs its own Rust toolchain and Cargo proxies. Windows Firewall permits
outbound connections to the CI LAN.

The script grants **Create symbolic links** to the configured S4U task user and
Network Service. It reads the account from existing worker tasks or uses the
provisioning account on a fresh host. Supply `-ScheduledUser 'DOMAIN\ci'` if the
new tasks will use a different account. Restart the idle tasks so their limited
startup tokens see the new right and PATH. Verify symlink creation, tool paths,
compilation and packaging in a real scheduled job on each host.
[Scheduled worker installation and updates](START.md)

## Optional Windows base VM

Use GitHub's unmodified Packer recipes from
[actions/runner-images](https://github.com/actions/runner-images). Choose the
completed [image release](https://github.com/actions/runner-images/releases) for
Windows and check out its tag when cloning. The release assets contain image
metadata and software inventories. Build the guest image first, then install and
register FalconDev in each guest that will run jobs. Give each guest network
access to the LAN cache endpoint.

### Windows x64

GitHub maps `windows-latest` to Windows Server with Visual Studio. Its
[Windows Packer build](https://github.com/actions/runner-images/blob/main/images/windows/templates/build.windows-2025-vs2026.pkr.hcl)
creates an Azure managed image. Use a build machine with the prerequisites and
Azure authentication in
[GitHub's image-generation guide](https://github.com/actions/runner-images/blob/main/docs/create-image-and-azure-resources.md).
In PowerShell:

```powershell
$release = Read-Host 'GitHub runner-images release tag for win25-vs2026'
git clone --branch $release --depth 1 https://github.com/actions/runner-images.git
Set-Location runner-images
Import-Module .\helpers\GenerateResourcesAndImage.ps1
GenerateResourcesAndImage -ImageType Windows2025_vs2026 `
    -SubscriptionId (Read-Host 'Azure subscription ID') `
    -ResourceGroupName (Read-Host 'Existing Azure resource group') `
    -AzureLocation (Read-Host 'Azure region')
```

Create the Windows worker VM from the resulting managed image using the VM
deployment steps in GitHub's guide. This build consumes Azure resources. The
existing physical Windows workers require a separate deployment decision.

## Prepare each native instance

For macOS hosts, activate the `github-runner` profile from the macOS Nix
checkout with `make setup` and `make install PROFILE=github-runner`. Follow that
profile's instructions for Xcode and its license. Open a fresh shell as the CI
account before installing slots.

Scheduled workers enroll through the [scheduler dashboard](START.md). Their job
files, Rust and Python toolchains, package caches and Azure CLI state live under
the disposable slot tree. Preserve the slot-specific sccache port. The worker
advertises capacity after cleanup when the job volume has at least 50 GiB free.
Measure the workload's actual requirement before occupying both slots on a host.

## Routing and outage qualification

Set both repository variables `CI_WINDOWS_USE_GITHUB_HOSTED` and
`CI_MACOS_USE_GITHUB_HOSTED` to `true` during rollout. After provisioning,
qualify one worker per platform, then set that platform's override to `false`.
Queueing is deliberate; an override affects newly evaluated jobs. Cancel queued
work and start a fresh qualifying run when switching execution location.

Run the manually dispatched **Qualify self-hosted workers** workflow with the
chosen platform. The workflow exercises shared suites and application tests.

A successful cache probe enables NAS-backed cache clients. Misconfiguration or
NAS unavailability disables shared caches and retains disk caching. Required
artifact requests from FalconDev workers go through the NAS to GitHub's Results
service. Qualification uploads a sample from the native worker and downloads it
on a GitHub-hosted worker to verify the handoff. GitHub-hosted workers use
GitHub caching directly.

Verify cache saves and second-run restores through server metrics and sccache
statistics. During a NAS outage, use the platform's hosted override for jobs
that publish artifacts and rerun those jobs. Test sibling workers concurrently
and verify cleanup isolation.

## Measure two simultaneous jobs

Start the host sampler as the CI user before dispatch. Keep it running until
both listeners finish their cache and artifact post-actions and both slot trees
have been reclaimed. Keep the output outside all job trees. On the Mac, set
`worker_name` to the enrolled machine name and run:

```sh
python3 scripts/measure-worker-capacity.py \
  --slots "$HOME/Library/Application Support/OpenSpeleo/scheduler/$worker_name/slots" \
  --output "$HOME/worker-capacity.jsonl"
```

On Windows, set `$WorkerName` to the enrolled machine name and run in
PowerShell:

```powershell
python scripts/measure-worker-capacity.py --slots "$env:LOCALAPPDATA\OpenSpeleo\scheduler\$WorkerName\slots" --output "$env:TEMP\worker-capacity.jsonl"
```

Ctrl+C ends sampling. Use `--duration-seconds` for a bounded recording. Every
two seconds the sampler records UTC, GitHub runner names from active slot
leases, available physical memory and free bytes on the disposable job
filesystem. It reads volume and OS counters without walking either checkout. The
summary gives the lowest observed headroom and largest observed disk increase
above the starting baseline. macOS available memory counts free and inactive
pages. Windows reports available physical memory. Use a quiet host and keep both
overlapping runner names in the record. Peaks between samples can be missed.

For each job, align the samples with GitHub's UTC step boundaries, including SDK
archiving, upload and cache post-actions. Retain this timeline, the completed
job links and the sampler output together.

```sh
gh api "repos/$repo/actions/jobs/$job_id" \
  --jq '{html_url,runner_name,started_at,completed_at,steps:[.steps[]|{name,started_at,completed_at,conclusion}]}'
```
