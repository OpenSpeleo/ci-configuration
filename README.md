# OpenSpeleo CI configuration

This repository owns native Windows x64, macOS ARM64 and Ubuntu x64 runner
provisioning, the NAS cache deployment and the OpenSpeleo runner scheduler.

| Need                                                      | Start here                                                                                                                |
| --------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------- |
| Build the native worker CLI                               | [Rust worker](src-runner/README.md)                                                                                       |
| Grant repository access or verify native job placement    | [Repository access and native placement](docs/REPOSITORIES.md)                                                            |
| Build the scheduler                                       | [Scheduler design and implementation plan](docs/SCHEDULER.md)                                                             |
| Prepare a Windows host, Apple Silicon host or runner slot | [Worker provisioning](docs/WORKERS.md)                                                                                    |
| Install Windows build and signing dependencies            | [PowerShell installer](tools/setup-windows-runner.ps1)                                                                    |
| Deploy the LAN results cache                              | [Compose service](docker/actions-cache-server/compose.yaml) and [deployment instructions](docs/WORKERS.md#nas-deployment) |

Copy [compose.yaml](compose.yaml) to the NAS. It contains the dashboard login
and pulls `ghcr.io/openspeleo/ci-configuration:latest`.

```sh
docker compose up -d --pull always
```

Sign in and select **Connect GitHub**. Approve and install the app for the
selected organization. The scheduler generates worker TLS credentials and saves
the GitHub registration in the named volume.

Open the live activity dashboard at `http://<NAS-IP>:8090` for queue depth,
running jobs, host slots and recent completions.

See [Start the scheduler](docs/START.md) for GitHub App configuration, native
slot enrollment, and readiness checks.

## Development checks

With uv, Bun and prek installed, run `prek install` once to enable the commit
hook. Use `prek run --all-files` to run the same checks as CI. Pull requests to
`master` run prek, scheduler tests, and native worker tests. Run the CLI suite
locally with
`cargo test --locked --manifest-path src-runner/Cargo.toml --test cli`.

## Python scheduler

From the repository root, start the scheduler with
`uv run --locked --project scheduler scheduler/main.py`. Supply
`DASHBOARD_USERNAME` and `DASHBOARD_PASSWORD` in the environment. The controller
stores its managed identity under `/var/lib/ospl/identity`. For a local process,
give its account write access to `/var/lib/ospl`.

Run the controller tests with
`cd scheduler && uv run --locked python -m unittest discover -s tests`. The
image installs dependencies from `scheduler/uv.lock` and starts via `uv run`.
