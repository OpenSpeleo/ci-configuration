use super::*;
use serde_json::json;
use std::time::{Instant, SystemTime};
fn managed_files() -> Vec<String> {
    vec![
        exe(),
        "worker.json".into(),
        "worker-commit".into(),
        "ci-runner-packages.json".into(),
        "host.pem".into(),
        "host-key.pem".into(),
    ]
}
/// Run the installed revision from a separate file so the OS can replace it.
pub fn handoff(root: &Path, action: &str, force: bool) -> Result<()> {
    let installed = root.join(exe());
    let temporary = tempfile::Builder::new().prefix("ospl-worker-").tempdir()?;
    let helper = temporary.path().join(exe());
    fs::copy(&installed, &helper).context("Copy installed worker for maintenance")?;
    let mut cmd = Command::new(&helper);
    cmd.arg(action);
    if force {
        cmd.arg("--force");
    }
    let mut child = cmd.spawn()?;
    if cfg!(windows) && env::current_exe()?.canonicalize()? == installed.canonicalize()? {
        // The process whose executable is being replaced must exit on Windows.
        let dir = temporary.keep();
        Command::new("powershell.exe").env("OSPL_HELPER",child.id().to_string())
            .env("OSPL_TEMP",dir).args(["-NoProfile","-Command",
              "Wait-Process -Id $env:OSPL_HELPER -ErrorAction SilentlyContinue; Remove-Item -Recurse -Force -LiteralPath $env:OSPL_TEMP"]).spawn()?;
        println!("Maintenance handed off to process {}.", child.id());
    } else {
        ensure!(child.wait()?.success(), "Worker maintenance failed");
    }
    Ok(())
}
pub fn stage(root: &Path, cfg: &Config, force: bool) -> Result<()> {
    let id = Uuid::new_v4().simple().to_string();
    let mut work = tempfile::Builder::new()
        .prefix("update-")
        .tempdir_in(root)?;
    let client = agent(root, "host")?;
    let url = format!("{}/v1/hosts/update", cfg.url);
    let mut response = client
        .post(&url)
        .header("X-Update-ID", &id)
        .header("X-Worker-Force", if force { "1" } else { "0" })
        .send_empty()?;
    let result = (|| -> Result<()> {
        let mut f = tempfile::tempfile()?;
        io::copy(&mut response.body_mut().as_reader(), &mut f)?;
        let mut zip = zip::ZipArchive::new(f)?;
        for name in managed_files()
            .into_iter()
            .chain(["binary.sha256".into(), "server-ca.pem".into()])
        {
            io::copy(
                &mut zip.by_name(&name)?,
                &mut fs::File::create(work.path().join(name))?,
            )?;
        }
        let next = Config::load(work.path())?;
        ensure!(
            next.pool == pool()?
                && next.url == cfg.url
                && next.host == cfg.host
                && next.slots == cfg.slots,
            "Update kit does not match installed worker"
        );
        ensure!(
            fs::read_to_string(work.path().join("binary.sha256"))?.trim()
                == digest(&fs::read(work.path().join(exe()))?),
            "Binary checksum mismatch"
        );
        ensure!(
            fs::read(work.path().join("server-ca.pem"))? == fs::read(root.join("server-ca.pem"))?,
            "Unexpected scheduler authority"
        );
        let _ = agent(work.path(), "host")?;
        let backup = work.path().join("backup");
        fs::create_dir(&backup)?;
        for name in managed_files() {
            fs::copy(root.join(&name), backup.join(name))?;
        }
        fs::set_permissions(
            work.path().join(exe()),
            fs::metadata(root.join(exe()))?.permissions(),
        )?;
        let catalog = "ci-runner-packages.json";
        let replace_runner = fs::read(root.join(catalog))? != fs::read(work.path().join(catalog))?;
        if replace_runner {
            for n in 1..=cfg.slots {
                slot::provision(work.path(), n, &next)?;
            }
        }
        let mut moved = Vec::new();
        service::stop(root, cfg, force)?;
        let switch = (|| -> Result<()> {
            for name in managed_files() {
                // Windows can briefly retain the exiting launcher's image mapping.
                let dest = root.join(&name);
                let deadline = Instant::now() + Duration::from_secs(10);
                loop {
                    match fs::rename(work.path().join(&name), &dest) {
                        Ok(()) => break,
                        Err(e) if Instant::now() >= deadline => return Err(e.into()),
                        Err(_) => std::thread::sleep(Duration::from_millis(150)),
                    }
                }
            }
            if replace_runner {
                for n in 1..=cfg.slots {
                    for folder in ["bin", "externals"] {
                        let current = slot::dir(root, n).join(folder);
                        let previous = backup.join(format!("slot-{n}-{folder}"));
                        fs::rename(&current, &previous)?;
                        moved.push((current.clone(), previous));
                        fs::rename(slot::dir(work.path(), n).join(folder), current)?;
                    }
                }
            }
            let since = SystemTime::now();
            service::start(root, cfg)?;
            service::healthy(root, cfg, since)?;
            client
                .patch(&url)
                .header("X-Update-ID", &id)
                .header("X-Worker-Force", if force { "1" } else { "0" })
                .send_json(json!({"machine":machine()?}))?;
            Ok(())
        })();
        if switch.is_err() {
            // Retain recovery data if the OS also refuses the rollback.
            work.disable_cleanup(true);
            service::stop(root, cfg, true)?;
            for (current, previous) in moved.into_iter().rev() {
                if current.try_exists()? {
                    fs::remove_dir_all(&current)?;
                }
                fs::rename(previous, current)?;
            }
            for name in managed_files() {
                fs::rename(work.path().join("backup").join(&name), root.join(&name))?;
            }
            let since = SystemTime::now();
            service::start(root, cfg)?;
            service::healthy(root, cfg, since)?;
            work.disable_cleanup(false);
        }
        switch
    })();
    let release = client.delete(url).header("X-Update-ID", &id).call();
    result?;
    release?;
    Ok(())
}
pub fn uninstall(root: &Path, cfg: &Config) -> Result<()> {
    service::stop(root, cfg, true)?;
    service::unregister(cfg)?;
    let result = agent(root, "host").and_then(|c| {
        Ok(
            c.delete(format!("{}/v1/hosts/{}/registration", cfg.url, cfg.host))
                .header("X-Worker-Machine", &machine()?)
                .call()?,
        )
    });
    for n in 1..=cfg.slots {
        slot::cleanup(&slot::dir(root, n))?;
    }
    fs::remove_dir_all(root)?;
    result.context("Check remaining registration in the scheduler dashboard")?;
    Ok(())
}
