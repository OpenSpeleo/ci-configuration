use super::*;
use serde_json::{Value, json};
use std::{
    process::{Child, Stdio},
    thread,
    time::Duration,
};
pub fn dir(root: &Path, n: u32) -> PathBuf {
    root.join("slots").join(n.to_string())
}
pub fn provision(root: &Path, n: u32, cfg: &Config) -> Result<()> {
    let slot = dir(root, n);
    fs::create_dir_all(&slot)?;
    let packages: Value = serde_json::from_slice(&fs::read(root.join("ci-runner-packages.json"))?)?;
    let key = match cfg.pool.as_str() {
        "ospl-linux-x64" => "linux-x64",
        "ospl-windows-x64" => "win-x64",
        "ospl-macos-arm64" => "osx-arm64",
        _ => bail!("Unsupported pool"),
    };
    let pkg = &packages[key];
    let url = pkg["url"].as_str().context("Missing runner URL")?;
    let tmp = tempfile::NamedTempFile::new_in(root)?;
    let mut input = ureq::get(url)
        .call()
        .with_context(|| format!("Downloading the runner package from {url}"))?
        .into_body()
        .into_reader();
    let mut file = tmp.reopen()?;
    io::copy(&mut input, &mut file)?;
    drop(file);
    let mut hash = Sha256::new();
    io::copy(&mut tmp.reopen()?, &mut hash)?;
    ensure!(
        Some(format!("{:x}", hash.finalize()).as_str()) == pkg["sha256"].as_str(),
        "Runner package checksum mismatch"
    );
    run(Command::new("tar")
        .arg("-xf")
        .arg(tmp.path())
        .arg("-C")
        .arg(slot))?;
    Ok(())
}
pub fn workspace(slot: &Path) -> Result<PathBuf> {
    let hash = digest(slot.to_string_lossy().as_bytes());
    if cfg!(windows) {
        let parent = home()?.join(".ospl-jobs");
        fs::create_dir_all(&parent)?;
        ensure!(
            parent.canonicalize()? == home()?.canonicalize()?.join(".ospl-jobs"),
            "Redirected worker directory"
        );
        return Ok(parent.join(&hash[..16]));
    }
    if cfg!(target_os = "macos") {
        let parent = PathBuf::from("/private/tmp").join(format!(
            "openspeleo-jobs-{}",
            run(Command::new("id").arg("-u"))?
        ));
        fs::create_dir_all(&parent)?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            let m = fs::symlink_metadata(&parent)?;
            ensure!(
                m.is_dir() && m.uid() == fs::metadata(home()?)?.uid(),
                "Unsafe job directory"
            );
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(&parent, fs::Permissions::from_mode(0o700))?;
        }
        return Ok(parent.join(&hash[..24]));
    }
    Ok(slot.join("current-job"))
}
fn remove_owned_tree(path: &Path) -> io::Result<()> {
    #[cfg(windows)]
    fn clear_readonly(path: &Path) -> io::Result<()> {
        use std::os::windows::fs::MetadataExt;
        let meta = fs::symlink_metadata(path)?;
        if meta.file_attributes() & 0x400 != 0 {
            return Ok(());
        }
        if meta.is_dir() {
            for child in fs::read_dir(path)? {
                clear_readonly(&child?.path())?;
            }
        }
        let mut perms = meta.permissions();
        if perms.readonly() {
            perms.set_readonly(false);
            fs::set_permissions(path, perms)?;
        }
        Ok(())
    }
    #[cfg(windows)]
    if let Err(error) = fs::remove_dir_all(path) {
        if error.kind() != io::ErrorKind::PermissionDenied {
            return Err(error);
        }
        clear_readonly(path)?;
    } else {
        return Ok(());
    }
    fs::remove_dir_all(path)
}
fn remove_owned_file(path: &Path) -> io::Result<()> {
    #[cfg(windows)]
    if let Err(error) = fs::remove_file(path) {
        if error.kind() != io::ErrorKind::PermissionDenied {
            return Err(error);
        }
        let meta = fs::symlink_metadata(path)?;
        if meta.file_type().is_symlink() || !meta.permissions().readonly() {
            return Err(error);
        }
        let mut permissions = meta.permissions();
        permissions.set_readonly(false);
        fs::set_permissions(path, permissions)?;
    } else {
        return Ok(());
    }
    fs::remove_file(path)
}
pub fn cleanup(slot: &Path) -> Result<()> {
    let path = workspace(slot)?;
    if path.try_exists()? {
        ensure!(
            path.canonicalize()?
                == path
                    .parent()
                    .context("job parent")?
                    .canonicalize()?
                    .join(path.file_name().unwrap()),
            "Redirected workspace"
        );
        remove_owned_tree(&path)?
    }
    Ok(())
}
/// A runner invokes the hook before checkout and after its post-job actions.
pub fn clean_workspace() -> Result<()> {
    let root =
        PathBuf::from(env::var_os("CI_RUNNER_ROOT").context("Missing job root")?).canonicalize()?;
    let work = root.join("_work");
    let path = PathBuf::from(env::var_os("GITHUB_WORKSPACE").context("Missing checkout path")?);
    // Windows canonical paths may include the extended-length prefix.
    // Resolve existing parents individually so junctions cannot redirect removal.
    let parent = path.parent().context("Missing checkout parent")?;
    let grandparent = parent.parent().context("Missing work directory")?;
    fs::create_dir_all(&work)?;
    ensure!(
        grandparent.canonicalize()? == work
            && parent.file_name().is_some()
            && path.file_name().is_some(),
        "Checkout is outside the job work directory"
    );
    let owned = work.join(parent.file_name().unwrap());
    fs::create_dir_all(&owned)?;
    ensure!(owned.canonicalize()? == owned, "Redirected checkout parent");
    let checkout = owned.join(path.file_name().unwrap());
    if checkout.try_exists()? {
        ensure!(checkout.canonicalize()? == checkout, "Redirected checkout");
        // The hook shell can have the checkout as its working directory. Keep
        // that directory in place so Windows does not reject its removal.
        for entry in fs::read_dir(&checkout)? {
            let entry = entry?;
            let path = entry.path();
            let kind = entry.file_type()?;
            if kind.is_dir() {
                remove_owned_tree(&path)
            } else {
                #[cfg(windows)]
                {
                    use std::os::windows::fs::MetadataExt;
                    if kind.is_symlink() && entry.metadata()?.file_attributes() & 0x10 != 0 {
                        fs::remove_dir(&path).with_context(|| {
                            format!("Cleaning checkout entry {}", path.display())
                        })?;
                        continue;
                    }
                }
                remove_owned_file(&path)
            }
            .with_context(|| format!("Cleaning checkout entry {}", path.display()))?;
        }
    } else {
        fs::create_dir(checkout)?;
    }
    Ok(())
}
fn launch(slot: &Path, n: u32, cfg: &Config, jit: &str) -> Result<Child> {
    let job = workspace(slot)?;
    fs::create_dir_all(job.parent().unwrap())?;
    fs::create_dir(&job)?;
    for name in ["bin", "externals"] {
        if cfg!(windows) {
            let status = Command::new("robocopy")
                .arg(slot.join(name))
                .arg(job.join(name))
                .args(["/E", "/SL", "/NFL", "/NDL", "/NJH", "/NJS"])
                .status()?;
            ensure!(status.code().is_some_and(|n| n < 8), "Runner copy failed")
        } else {
            run(Command::new("cp").arg("-RP").arg(slot.join(name)).arg(&job))?;
        }
    }
    let cache = job.join("cache");
    let tmp = job.join("tmp");
    fs::create_dir(&cache)?;
    fs::create_dir(&tmp)?;
    let mut c = Command::new(
        job.join("bin")
            .join(format!("Runner.Listener{}", env::consts::EXE_SUFFIX)),
    );
    for (k, v) in [
        ("SCCACHE_DIR", "sccache"),
        ("RUNNER_TOOL_CACHE", "tools"),
        ("AGENT_TOOLSDIRECTORY", "tools"),
        ("CARGO_HOME", "cargo"),
        ("RUSTUP_HOME", "rustup"),
        ("UV_CACHE_DIR", "uv"),
        ("UV_PYTHON_INSTALL_DIR", "uv-python"),
        ("UV_PYTHON_BIN_DIR", "uv-bin"),
        ("PIP_CACHE_DIR", "pip"),
        ("BUN_INSTALL_CACHE_DIR", "bun"),
        ("npm_config_cache", "npm"),
        ("PREK_HOME", "prek"),
    ] {
        c.env(k, cache.join(v));
    }
    for k in ["TMP", "TEMP", "TMPDIR"] {
        c.env(k, &tmp);
    }
    let hook = if cfg!(windows) {
        let path = job.join("cleanup.ps1");
        fs::write(
            &path,
            "& $env:OSPL_WORKER_EXE clean-workspace\nexit $LASTEXITCODE\n",
        )?;
        path
    } else {
        let path = job.join("cleanup.sh");
        fs::write(
            &path,
            "#!/bin/sh\nexec \"$OSPL_WORKER_EXE\" clean-workspace\n",
        )?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(&path, fs::Permissions::from_mode(0o700))?;
        }
        path
    };
    c.env("OSPL_WORKER_EXE", env::current_exe()?)
        .env("ACTIONS_RUNNER_HOOK_JOB_STARTED", &hook)
        .env("ACTIONS_RUNNER_HOOK_JOB_COMPLETED", &hook);
    let log = fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(slot.join("agent.log"))?;
    Ok(c.current_dir(&job)
        .arg("run")
        .env("CI_RUNNER_ROOT", &job)
        .env("CI_RUNNER_CACHE_ROOT", &cache)
        .env("XDG_CACHE_HOME", &cache)
        .env("AZURE_CONFIG_DIR", job.join("azure"))
        .env("SCCACHE_SERVER_PORT", (4400 + n).to_string())
        .env("CUSTOM_ACTIONS_RESULTS_URL", &cfg.cache_url)
        .env("ACTIONS_RUNNER_INPUT_JITCONFIG", jit)
        .stdin(Stdio::null())
        .stdout(log.try_clone()?)
        .stderr(log)
        .spawn()?)
}
pub fn serve(root: &Path, n: u32) -> Result<()> {
    let cfg = Config::load(root)?;
    ensure!(n > 0 && n <= cfg.slots, "Unknown slot");
    let slot = dir(root, n);
    let _lock = lock(&slot, "supervisor.lock")?;
    let lease = slot.join(".scheduler-lease");
    ensure!(!lease.try_exists()?, "Outstanding runner lease");
    let client = agent(root, "host")?;
    let commit = fs::read_to_string(root.join("worker-commit"))?;
    let mut child: Option<Child> = None;
    let mut active = String::new();
    let completion = slot.join(".scheduler-finished");
    let mut finished = if completion.try_exists()? {
        fs::read_to_string(&completion)?
    } else {
        String::new()
    };
    loop {
        if let Some(c) = child.as_mut()
            && c.try_wait()?.is_some()
        {
            child = None;
            finished = std::mem::take(&mut active);
            fs::rename(&lease, &completion)?;
        }
        let admission = fs::OpenOptions::new()
            .create(true)
            .truncate(false)
            .read(true)
            .write(true)
            .open(slot.join("admission.lock"))?;
        admission.lock()?;
        let available = child.is_none()
            && cleanup(&slot).is_ok()
            && fs2::available_space(workspace(&slot)?.parent().context("Missing job parent")?)?
                >= 50 * 1024u64.pow(3);
        let report = json!({"slot":n,"commit":commit.trim(),"active":active,"finished":finished,"available":available});
        match client
            .post(format!("{}/v1/slots/sync", cfg.url))
            .send_json(report)
        {
            Ok(mut response) => {
                fs::OpenOptions::new()
                    .write(true)
                    .create(true)
                    .truncate(false)
                    .open(slot.join(".scheduler-heartbeat"))?
                    .set_modified(std::time::SystemTime::now())?;
                if !finished.is_empty() {
                    fs::remove_file(&completion)?;
                    finished.clear();
                }
                if response.status() == 200 {
                    let a: Value = response.body_mut().read_json()?;
                    ensure!(available, "Unexpected assignment");
                    active = a["lease"].as_str().context("Missing lease")?.into();
                    let jit = a["jit"].as_str().context("Missing JIT config")?;
                    let mut f = fs::OpenOptions::new()
                        .create_new(true)
                        .write(true)
                        .open(&lease)?;
                    f.write_all(active.as_bytes())?;
                    f.sync_all()?;
                    match launch(&slot, n, &cfg, jit) {
                        Ok(c) => child = Some(c),
                        Err(e) => {
                            fs::remove_file(lease)?;
                            return Err(e);
                        }
                    }
                }
            }
            Err(e) => eprintln!("Scheduler unavailable: {e}"),
        }
        drop(admission);
        thread::sleep(Duration::from_secs(3));
    }
}
