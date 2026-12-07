# ospl-worker

Build from this directory with stable Rust.

```sh
cargo build --locked --release
cargo test --locked
```

The executable is in `target/release`. Run `ospl-worker --help` for the
commands. The release profile disables optimization and LTO and strips debug
information.

`cargo test --locked` runs the Rust unit tests and invokes the worker binary
against temporary installations to exercise each CLI command. The native
lifecycle suite also installs a real service and tests its interaction with a
local Rust mTLS scheduler fixture, including forced updates and rollback. Run
`cargo test --locked --test native_worker -- --ignored` on a host with native
service management access. CI runs this test on each supported platform.

CI runs the native build and service lifecycle tests on GitHub's
`windows-latest`, `macos-latest` and `ubuntu-latest` runners. It stages the
three artifacts under `worker-binaries/<pool>/` before building the scheduler
image. For a local scheduler image build, populate those directories with the
corresponding native builds first.

Copy the command for your platform under **Install a worker** on the dashboard.
It downloads the enrollment kit and runs the native installer. See the
[worker guide](../docs/START.md).
