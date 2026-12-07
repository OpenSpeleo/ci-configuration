//! Exercise the shipped command line without enrolling a host or changing OS services.
use serde_json::json;
use std::{
    env, fs,
    path::{Path, PathBuf},
    process::{Command, Output},
};
use tempfile::TempDir;

const WORKER: &str = env!("CARGO_BIN_EXE_ospl-worker");

struct Host {
    home: TempDir,
    kit: PathBuf,
    installed: PathBuf,
}

impl Host {
    fn new() -> Self {
        let worker = Path::new(WORKER);
        // Keep the fixture on the same filesystem so staging a runnable binary
        // never opens it for writing while parallel tests spawn processes.
        let home = tempfile::tempdir_in(worker.parent().unwrap()).unwrap();
        let kit = home.path().join("kit");
        fs::create_dir(&kit).unwrap();
        let kit = kit.join(worker.file_name().unwrap());
        fs::hard_link(worker, &kit).unwrap();
        let data = match env::consts::OS {
            "windows" => home.path().to_owned(),
            "macos" => home.path().join("Library/Application Support"),
            _ => home.path().join(".local/share"),
        };
        Self {
            home,
            kit,
            installed: data.join("OpenSpeleo/worker"),
        }
    }

    fn configure(&self) {
        fs::create_dir_all(self.installed.join("slots/1")).unwrap();
        self.write_config(&self.installed, "test-pool");
    }

    fn write_config(&self, dir: &Path, pool: &str) {
        let cfg = json!({"host":"test", "pool":pool, "slots":1,
            "url":"https://localhost", "cache_url":"http://localhost/"});
        fs::write(dir.join("worker.json"), cfg.to_string()).unwrap();
    }

    fn command(&self, args: &[&str]) -> Command {
        let mut cmd = Command::new(&self.kit);
        cmd.args(args)
            .env("HOME", self.home.path())
            .env("USERPROFILE", self.home.path())
            .env("LOCALAPPDATA", self.home.path());
        cmd
    }

    fn maintenance_lock(&self) -> fs::File {
        let lock = fs::File::create(
            self.installed
                .parent()
                .unwrap()
                .join("worker-maintenance.lock"),
        )
        .unwrap();
        lock.lock().unwrap();
        lock
    }

    fn install_binary(&self) {
        fs::hard_link(
            &self.kit,
            self.installed.join(self.kit.file_name().unwrap()),
        )
        .unwrap();
    }
}

fn fails_with(output: Output, message: &str) {
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(!output.status.success(), "unexpected success: {stderr}");
    assert!(
        stderr.contains(message),
        "expected {message:?} in {stderr:?}"
    );
}

#[test]
fn install_rejects_a_kit_for_a_different_platform_before_enrollment() {
    let host = Host::new();
    host.write_config(host.kit.parent().unwrap(), "wrong-platform");
    fails_with(
        host.command(&["install"]).output().unwrap(),
        "Download the kit for this platform",
    );
    assert!(!host.installed.join("enrollment-claim").exists());
}

#[test]
fn start_respects_an_in_progress_maintenance_operation() {
    let host = Host::new();
    host.configure();
    let _guard = host.maintenance_lock();
    fails_with(
        host.command(&["start"]).output().unwrap(),
        "Another worker operation is running",
    );
}

#[test]
fn status_reports_an_uninstalled_account_without_enrolling_it() {
    let host = Host::new();
    fails_with(
        host.command(&["status"]).output().unwrap(),
        "No installed worker configuration",
    );
    assert!(!host.installed.join("worker.json").exists());
}

#[test]
fn stop_preserves_a_busy_slots_lease() {
    let host = Host::new();
    host.configure();
    let marker = host.installed.join("slots/1/.scheduler-lease");
    fs::write(&marker, "active-job").unwrap();
    fails_with(
        host.command(&["stop"]).output().unwrap(),
        "Slot 1 holds a runner lease",
    );
    assert_eq!(fs::read_to_string(marker).unwrap(), "active-job");
}

#[test]
fn update_preserves_the_installation_if_it_cannot_authenticate() {
    let host = Host::new();
    host.configure();
    host.install_binary();
    let revision = host.installed.join("worker-commit");
    fs::write(&revision, "original").unwrap();
    fs::write(host.installed.join("host.pem"), "invalid certificate").unwrap();
    for args in [&["update"][..], &["update", "--force"][..]] {
        fails_with(
            host.command(args).output().unwrap(),
            "Worker maintenance failed",
        );
        assert_eq!(fs::read_to_string(&revision).unwrap(), "original");
        assert!(
            !fs::read_dir(&host.installed)
                .unwrap()
                .flatten()
                .any(|e| e.file_name().to_string_lossy().starts_with("update-"))
        );
    }
}

#[test]
fn uninstall_handoff_respects_the_installed_workers_lock() {
    let host = Host::new();
    host.configure();
    host.install_binary();
    let _guard = host.maintenance_lock();
    fails_with(
        host.command(&["uninstall"]).output().unwrap(),
        "Another worker operation is running",
    );
    assert!(host.installed.join("worker.json").is_file());
}

#[test]
fn run_slot_rejects_an_unconfigured_slot_number() {
    let host = Host::new();
    host.write_config(host.kit.parent().unwrap(), "test-pool");
    fails_with(
        host.command(&["run-slot", "2"]).output().unwrap(),
        "Unknown slot",
    );
}

#[test]
fn clean_workspace_removes_only_the_requested_checkout() {
    let host = Host::new();
    let root = host.home.path().join("job");
    let checkout = root.join("_work/repo/repo");
    fs::create_dir_all(&checkout).unwrap();
    fs::write(checkout.join("old"), "old").unwrap();
    fs::create_dir(checkout.join("nested")).unwrap();
    fs::write(checkout.join("nested/file"), "old").unwrap();
    let neighbor = checkout.with_file_name("neighbor");
    fs::write(&neighbor, "keep").unwrap();
    let output = host
        .command(&["clean-workspace"])
        .env("CI_RUNNER_ROOT", &root)
        .env("GITHUB_WORKSPACE", &checkout)
        .current_dir(&checkout)
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert_eq!(fs::read_dir(checkout).unwrap().count(), 0);
    assert_eq!(fs::read_to_string(neighbor).unwrap(), "keep");
}

#[cfg(windows)]
#[test]
fn clean_workspace_reports_a_locked_file() {
    use std::os::windows::fs::OpenOptionsExt;

    let host = Host::new();
    let root = host.home.path().join("job");
    let checkout = root.join("_work/repo/repo");
    fs::create_dir_all(&checkout).unwrap();
    let locked = checkout.join("locked");
    let handle = fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .share_mode(0)
        .open(&locked)
        .unwrap();
    let output = host
        .command(&["clean-workspace"])
        .env("CI_RUNNER_ROOT", &root)
        .env("GITHUB_WORKSPACE", &checkout)
        .current_dir(&checkout)
        .output()
        .unwrap();
    fails_with(output, "Cleaning checkout entry");
    drop(handle);
    assert!(locked.exists());
}

#[test]
fn help_and_version_are_available_before_install() {
    let host = Host::new();
    let help = host.command(&["--help"]).output().unwrap();
    assert!(help.status.success());
    let text = String::from_utf8(help.stdout).unwrap();
    for action in ["install", "start", "status", "stop", "update", "uninstall"] {
        assert!(
            text.lines()
                .any(|l| l.split_whitespace().next() == Some(action))
        );
    }
    for action in [
        "run-slot",
        "clean-workspace",
        "apply-update",
        "remove-installation",
    ] {
        assert!(!text.contains(action));
    }
    let version = host.command(&["--version"]).output().unwrap();
    assert!(version.status.success());
    assert_eq!(
        String::from_utf8(version.stdout).unwrap().trim(),
        concat!("ospl-worker ", env!("CARGO_PKG_VERSION"))
    );
}
