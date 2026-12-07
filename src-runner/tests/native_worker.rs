//! Native service test. Run explicitly under a desktop CI user with service management access.
#[path = "support/scheduler.rs"]
mod scheduler;
use anyhow::{Context, Result, bail, ensure};
use scheduler::Scheduler;
use std::{
    env, fs,
    io::{Read, Seek, Write},
    net::{TcpListener, TcpStream},
    path::{Path, PathBuf},
    process::{Command, Stdio},
    thread,
    time::{Duration, Instant, SystemTime},
};
use tempfile::TempDir;
use uuid::Uuid;

struct Worker {
    root: TempDir,
    home: PathBuf,
    installed: PathBuf,
    cli: PathBuf,
    name: String,
}

impl Worker {
    fn new() -> Result<Self> {
        let root = tempfile::tempdir()?;
        let home = root.path().join("test account");
        let kit = root.path().join("kit");
        fs::create_dir(&home)?;
        fs::create_dir(&kit)?;
        let source = Path::new(env!("CARGO_BIN_EXE_ospl-worker"));
        let cli = kit.join(source.file_name().unwrap());
        fs::copy(source, &cli)?;
        let data = match env::consts::OS {
            "windows" => home.clone(),
            "macos" => home.join("Library/Application Support"),
            _ => home.join(".local/share"),
        };
        Ok(Self {
            root,
            home,
            installed: data.join("OpenSpeleo/worker"),
            cli,
            name: format!("native-test-{}", Uuid::new_v4().simple()),
        })
    }

    fn invoke(&self, args: &[&str], success: bool) -> Result<String> {
        let mut log = tempfile::tempfile()?;
        let mut child = Command::new(&self.cli)
            .args(args)
            .env("HOME", &self.home)
            .env("LOCALAPPDATA", &self.home)
            .stdin(Stdio::piped())
            .stdout(log.try_clone()?)
            .stderr(log.try_clone()?)
            .spawn()?;
        if let Some(mut stdin) = child.stdin.take()
            && args == ["install"]
        {
            writeln!(stdin, "{}\n1", self.name)?;
        }
        let deadline = Instant::now() + Duration::from_secs(160);
        let status = loop {
            if let Some(status) = child.try_wait()? {
                break status;
            }
            if Instant::now() >= deadline {
                child.kill()?;
                child.wait()?;
                bail!("{args:?} timed out")
            }
            thread::sleep(Duration::from_millis(50));
        };
        log.rewind()?;
        let mut bytes = Vec::new();
        log.read_to_end(&mut bytes)?;
        let output = String::from_utf8_lossy(&bytes).into_owned();
        ensure!(
            status.success() == success,
            "{args:?} exited {status}: {output}"
        );
        Ok(output)
    }

    fn status(&self, state: &str, lease: &str) -> Result<()> {
        let expected = format!(
            "org.openspeleo.scheduler.{}.1: {state}, lease {lease}",
            self.name
        );
        let deadline = Instant::now() + Duration::from_secs(15);
        loop {
            let output = self.invoke(&["status"], true)?;
            if output.contains(&expected) {
                return Ok(());
            }
            ensure!(
                Instant::now() < deadline,
                "expected {expected:?}, got {output:?}"
            );
            thread::sleep(Duration::from_millis(250));
        }
    }

    fn package(&self) -> Result<Vec<u8>> {
        let package = self.root.path().join("package");
        fs::create_dir_all(package.join("bin"))?;
        fs::create_dir(package.join("externals"))?;
        let fixture = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/listener.rs");
        let status = Command::new("rustc")
            .arg(fixture)
            .arg("-o")
            .arg(
                package
                    .join("bin")
                    .join(format!("Runner.Listener{}", env::consts::EXE_SUFFIX)),
            )
            .status()?;
        ensure!(status.success(), "Failed to build fixture runner");
        let file = self.root.path().join(if cfg!(windows) {
            "runner.zip"
        } else {
            "runner.tar.gz"
        });
        let mut tar = Command::new("tar");
        tar.current_dir(&package)
            .arg(if cfg!(windows) { "-acf" } else { "-czf" })
            .arg(&file)
            .args(["bin", "externals"]);
        ensure!(tar.status()?.success(), "Failed to archive fixture runner");
        Ok(fs::read(file)?)
    }
}

struct Cleanup<'a>(&'a Worker);
impl Drop for Cleanup<'_> {
    fn drop(&mut self) {
        if self.0.installed.join("worker.json").exists()
            && let Err(error) = self.0.invoke(&["uninstall"], true)
        {
            eprintln!("Cleanup failed: {error:#}");
        }
    }
}

fn assign_runner(server: &Scheduler) -> Result<TcpStream> {
    let listener = TcpListener::bind("127.0.0.1:0")?;
    listener.set_nonblocking(true)?;
    server.state.lock().unwrap().assignment = Some(listener.local_addr()?.to_string());
    let deadline = Instant::now() + Duration::from_secs(45);
    loop {
        match listener.accept() {
            Ok((mut child, _)) => {
                child.set_nonblocking(false)?;
                child.set_read_timeout(Some(Duration::from_secs(10)))?;
                let mut ready = [0; 5];
                child.read_exact(&mut ready)?;
                ensure!(&ready == b"ready", "Unexpected fixture signal");
                return Ok(child);
            }
            Err(e) if e.kind() == std::io::ErrorKind::WouldBlock && Instant::now() < deadline => {
                thread::sleep(Duration::from_millis(100))
            }
            Err(e) => return Err(e).context("Waiting for the runner child to connect"),
        }
    }
}

#[test]
#[ignore = "registers real services; run with --test native_worker -- --ignored"]
fn native_worker_lifecycle() -> Result<()> {
    let worker = Worker::new()?;
    let (pool, key, running, stopped) = match env::consts::OS {
        "windows" => ("ospl-windows-x64", "win-x64", "running", "ready"),
        "macos" => ("ospl-macos-arm64", "osx-arm64", "running", "unloaded"),
        "linux" => ("ospl-linux-x64", "linux-x64", "active", "inactive"),
        other => bail!("Unsupported test platform {other}"),
    };
    let server = Scheduler::start(worker.package()?, pool, key)?;
    server.write_kit(worker.cli.parent().unwrap())?;
    let _cleanup = Cleanup(&worker);
    worker.invoke(&["install"], true)?;
    assert_eq!(
        server.state.lock().unwrap().host.as_ref(),
        Some(&worker.name)
    );
    worker.status(running, "idle")?;

    // An existing heartbeat must advance on subsequent successful syncs.
    let heartbeat = worker.installed.join("slots/1/.scheduler-heartbeat");
    fs::OpenOptions::new()
        .write(true)
        .open(&heartbeat)?
        .set_modified(SystemTime::UNIX_EPOCH)?;
    let deadline = Instant::now() + Duration::from_secs(20);
    while fs::metadata(&heartbeat)?.modified()? == SystemTime::UNIX_EPOCH {
        ensure!(
            Instant::now() < deadline,
            "Existing heartbeat never advanced"
        );
        thread::sleep(Duration::from_millis(200));
    }

    let lease = worker.installed.join("slots/1/.scheduler-lease");
    let runner = if fs2::available_space(&worker.installed)? >= 50 * 1024u64.pow(3) {
        let child = assign_runner(&server)?;
        worker.invoke(&["start"], true)?;
        Some(child)
    } else {
        fs::write(&lease, "busy")?;
        None
    };
    assert!(
        worker
            .invoke(&["stop"], false)?
            .contains("holds a runner lease")
    );
    worker.status(running, "held")?;
    worker.invoke(&["stop", "--force"], true)?;
    assert!(!lease.exists());
    if let Some(mut child) = runner {
        assert_eq!(child.read(&mut [0])?, 0);
    }
    worker.invoke(&["start"], true)?;
    worker.status(running, "idle")?;
    worker.invoke(&["stop"], true)?;
    worker.status(stopped, "idle")?;
    worker.invoke(&["start"], true)?;
    worker.status(running, "idle")?;

    let binary = fs::read(&worker.cli)?;
    let name = worker.cli.file_name().unwrap().to_str().unwrap();
    let commit = worker.installed.join("worker-commit");
    server.publish(&worker.name, name, &binary, &"b".repeat(40))?;
    worker.invoke(&["update"], true)?;
    assert_eq!(fs::read_to_string(&commit)?, "b".repeat(40));
    fs::write(&lease, "outstanding")?;
    server.publish(&worker.name, name, &binary, &"d".repeat(40))?;
    assert!(
        worker
            .invoke(&["update"], false)?
            .contains("holds a runner lease")
    );
    assert_eq!(fs::read_to_string(&commit)?, "b".repeat(40));
    worker.invoke(&["update", "--force"], true)?;
    assert_eq!(fs::read_to_string(&commit)?, "d".repeat(40));
    worker.status(running, "idle")?;

    server.publish(&worker.name, name, b"invalid executable", &"c".repeat(40))?;
    worker.invoke(&["update"], false)?;
    assert_eq!(fs::read_to_string(commit)?, "d".repeat(40));
    assert_eq!(fs::read(worker.installed.join(name))?, binary);
    worker.status(running, "idle")?;
    assert_eq!(server.state.lock().unwrap().confirmed, [false, true]);
    worker.invoke(&["uninstall"], true)?;
    assert!(!worker.installed.exists());
    assert!(server.state.lock().unwrap().host.is_none());
    Ok(())
}
