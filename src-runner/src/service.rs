use super::*;
use std::time::{Instant, SystemTime};
use sysinfo::{Pid, System};
pub fn ps(script: &str) -> Result<String> {
    run(Command::new("powershell.exe").args([
        "-NoProfile",
        "-Command",
        &format!("$ErrorActionPreference='Stop'; {script}"),
    ]))
}
fn label(cfg: &Config, n: u32) -> String {
    format!("org.openspeleo.scheduler.{}.{n}", cfg.host)
}
fn domain() -> Result<String> {
    Ok(format!("gui/{}", run(Command::new("id").arg("-u"))?))
}
fn plist_path(label: &str) -> Result<PathBuf> {
    Ok(home()?
        .join("Library/LaunchAgents")
        .join(format!("{label}.plist")))
}
pub fn check_service_conflicts() -> Result<()> {
    let found = if cfg!(windows) {
        !ps("Get-ScheduledTask | Where-Object TaskName -like 'org.openspeleo.scheduler.*' | Select-Object -ExpandProperty TaskName")?.is_empty()
    } else if cfg!(target_os = "macos") {
        let folder = home()?.join("Library/LaunchAgents");
        folder.exists()
            && fs::read_dir(folder)?.filter_map(Result::ok).any(|e| {
                e.file_name()
                    .to_string_lossy()
                    .starts_with("org.openspeleo.scheduler.")
            })
    } else {
        false
    };
    ensure!(!found, "Worker services already exist for this account");
    Ok(())
}
fn systemctl(args: &[&str]) -> Result<String> {
    run(Command::new("sudo").arg("systemctl").args(args))
}
pub fn register(root: &Path, cfg: &Config, n: u32) -> Result<()> {
    let name = label(cfg, n);
    let bin = root.join(exe());
    if cfg!(windows) {
        run(Command::new("powershell.exe")
            .env("OSPL_EXE", bin)
            .env("OSPL_LABEL", name)
            .env("OSPL_ARGS", format!("run-slot {n}"))
            .args([
                "-NoProfile",
                "-Command",
                include_str!("windows/register-slot.ps1"),
            ]))?;
    } else if cfg!(target_os = "macos") {
        if state(&name)? != "unloaded" {
            return Ok(());
        }
        let path = plist_path(&name)?;
        fs::create_dir_all(path.parent().unwrap())?;
        let log = slot::dir(root, n).join("agent.log");
        plist::to_file_xml(
            &path,
            &serde_json::json!({"Label":name,"ProgramArguments":[bin,"run-slot",n.to_string()],"EnvironmentVariables":{"PATH":env::var("PATH")?},"KeepAlive":true,"RunAtLoad":true,"StandardErrorPath":log,"StandardOutPath":log}),
        )?;
        run(Command::new("launchctl")
            .arg("bootstrap")
            .arg(domain()?)
            .arg(path))?;
    } else {
        let user = run(Command::new("id").arg("-un"))?;
        ensure!(
            user != "root"
                && user
                    .chars()
                    .all(|c| c.is_ascii_alphanumeric() || "_-.".contains(c)),
            "Run install as the CI account with sudo available"
        );
        let path = bin.to_str().context("Non-UTF8 path")?;
        ensure!(
            !path.contains(['\n', '\r', '"', '\\', '%', '$']),
            "Unsupported systemd executable path"
        );
        let mut unit = tempfile::NamedTempFile::new()?;
        write!(
            unit,
            "[Unit]\nDescription=OpenSpeleo slot {n}\nAfter=network-online.target\n[Service]\nUser={user}\nExecStart=\"{path}\" run-slot {n}\nRestart=always\nRestartSec=3\n[Install]\nWantedBy=multi-user.target\n"
        )?;
        run(Command::new("sudo")
            .args(["install", "-m", "644"])
            .arg(unit.path())
            .arg(format!("/etc/systemd/system/{name}.service")))?;
        systemctl(&["daemon-reload"])?;
        systemctl(&["enable", "--now", &name])?;
    }
    Ok(())
}
fn state(name: &str) -> Result<String> {
    if cfg!(windows) {
        return Ok(ps(&format!(
            "(Get-ScheduledTask -TaskName '{name}').State.ToString()"
        ))?
        .to_lowercase());
    }
    if cfg!(target_os = "linux") {
        return run(Command::new("systemctl").args([
            "show",
            "--property=ActiveState",
            "--value",
            name,
        ]));
    }
    let o = Command::new("launchctl")
        .arg("print")
        .arg(format!("{}/{name}", domain()?))
        .output()?;
    if !o.status.success() {
        ensure!(
            String::from_utf8_lossy(&o.stderr).contains("Could not find service"),
            "launchctl: {}",
            String::from_utf8_lossy(&o.stderr)
        );
        return Ok("unloaded".into());
    }
    Ok(String::from_utf8_lossy(&o.stdout)
        .lines()
        .find_map(|l| l.trim().strip_prefix("state = "))
        .context("Unknown launchd state")?
        .into())
}
pub fn status(root: &Path, cfg: &Config) -> Result<()> {
    for n in 1..=cfg.slots {
        let name = label(cfg, n);
        println!(
            "{name}: {}, lease {}",
            state(&name)?,
            if slot::dir(root, n).join(".scheduler-lease").try_exists()? {
                "held"
            } else {
                "idle"
            }
        );
    }
    Ok(())
}
pub fn start(_: &Path, cfg: &Config) -> Result<()> {
    for n in 1..=cfg.slots {
        let name = label(cfg, n);
        let s = state(&name)?;
        if s == "running" || s == "active" {
            continue;
        }
        if cfg!(windows) {
            ps(&format!("Start-ScheduledTask -TaskName '{name}'"))?;
        } else if cfg!(target_os = "linux") {
            systemctl(&["start", &name])?;
        } else if s == "unloaded" {
            run(Command::new("launchctl")
                .arg("bootstrap")
                .arg(domain()?)
                .arg(plist_path(&name)?))?;
        } else {
            run(Command::new("launchctl")
                .arg("kickstart")
                .arg(format!("{}/{name}", domain()?)))?;
        }
    }
    Ok(())
}
fn descendants(root: &Path, cfg: &Config) -> Result<Vec<(Pid, u64)>> {
    let sys = System::new_all();
    let bin = root.join(exe()).canonicalize()?;
    // A listener can outlive a crashed supervisor. Match its full private slot path.
    let mut runners = Vec::new();
    for n in 1..=cfg.slots {
        let bin = slot::workspace(&slot::dir(root, n))?.join("bin");
        for name in ["Runner.Listener", "Runner.Worker"] {
            if let Ok(path) = bin
                .join(format!("{name}{}", env::consts::EXE_SUFFIX))
                .canonicalize()
            {
                runners.push(path);
            }
        }
    }
    let mut pids: Vec<Pid> = sys
        .processes()
        .iter()
        .filter(|(_, p)| {
            p.exe()
                .and_then(|p| p.canonicalize().ok())
                .is_some_and(|path| {
                    runners.contains(&path)
                        || (path == bin && p.cmd().get(1).is_some_and(|s| s == "run-slot"))
                })
        })
        .map(|(pid, _)| *pid)
        .collect();
    let mut i = 0;
    while i < pids.len() {
        let parent = pids[i];
        for (pid, p) in sys.processes() {
            if p.parent() == Some(parent) && !pids.contains(pid) {
                pids.push(*pid)
            }
        }
        i += 1
    }
    Ok(pids
        .into_iter()
        .map(|pid| (pid, sys.process(pid).unwrap().start_time()))
        .collect())
}
pub fn stop(root: &Path, cfg: &Config, force: bool) -> Result<()> {
    let mut locks = Vec::new();
    for n in 1..=cfg.slots {
        let slot = slot::dir(root, n);
        let f = fs::OpenOptions::new()
            .create(true)
            .truncate(false)
            .read(true)
            .write(true)
            .open(slot.join("admission.lock"))?;
        f.lock()?;
        locks.push(f);
        ensure!(
            force || !slot.join(".scheduler-lease").try_exists()?,
            "Slot {n} holds a runner lease. Retry when idle or use stop --force."
        );
    }
    let tracked = if force {
        descendants(root, cfg)?
    } else {
        vec![]
    };
    for n in 1..=cfg.slots {
        let name = label(cfg, n);
        if cfg!(windows) {
            ps(&format!(
                r#"Stop-ScheduledTask -TaskName '{name}'
                $wait = [Diagnostics.Stopwatch]::StartNew()
                while ((Get-ScheduledTask -TaskName '{name}').State -in 'Running', 'Queued') {{
                    if ($wait.Elapsed.TotalSeconds -ge 30) {{ throw 'Timed out stopping {name}' }}
                    Start-Sleep -Milliseconds 200
                }}"#
            ))?;
        } else if cfg!(target_os = "linux") {
            systemctl(&["stop", &name])?;
        } else if state(&name)? != "unloaded" {
            run(Command::new("launchctl")
                .arg("bootout")
                .arg(format!("{}/{name}", domain()?)))?;
        }
    }
    if force {
        let deadline = Instant::now() + Duration::from_secs(30);
        loop {
            let sys = System::new_all();
            let mut remaining = false;
            for (pid, birth) in tracked.iter().rev() {
                if let Some(p) = sys.process(*pid).filter(|p| {
                    p.start_time() == *birth && p.status() != sysinfo::ProcessStatus::Zombie
                }) {
                    remaining = true;
                    p.kill();
                }
            }
            if !remaining {
                break;
            }
            ensure!(Instant::now() < deadline, "Runner processes still active");
            std::thread::sleep(Duration::from_millis(200));
        }
        for n in 1..=cfg.slots {
            let marker = slot::dir(root, n).join(".scheduler-lease");
            if marker.try_exists()? {
                let completed = marker.with_file_name(".scheduler-finished");
                fs::rename(marker, completed)?;
            }
        }
    }
    Ok(())
}
pub fn unregister(cfg: &Config) -> Result<()> {
    for n in 1..=cfg.slots {
        let name = label(cfg, n);
        if cfg!(windows) {
            ps(&format!(
                "Unregister-ScheduledTask -TaskName '{name}' -Confirm:$false"
            ))?;
        } else if cfg!(target_os = "linux") {
            systemctl(&["disable", &name])?;
            run(Command::new("sudo").args([
                "rm",
                "--",
                &format!("/etc/systemd/system/{name}.service"),
            ]))?;
        } else {
            fs::remove_file(plist_path(&name)?)?;
        }
    }
    if cfg!(target_os = "linux") {
        systemctl(&["daemon-reload"])?;
    }
    Ok(())
}
pub fn healthy(root: &Path, cfg: &Config, since: SystemTime) -> Result<()> {
    let deadline = Instant::now() + Duration::from_secs(60);
    loop {
        let pending = (1..=cfg.slots).find(|&n| {
            !fs::metadata(slot::dir(root, n).join(".scheduler-heartbeat"))
                .and_then(|m| m.modified())
                .is_ok_and(|t| t >= since)
        });
        let Some(n) = pending else {
            return Ok(());
        };
        if Instant::now() >= deadline {
            let name = label(cfg, n);
            let status = if cfg!(windows) {
                ps(&format!(
                    "$task = Get-ScheduledTask -TaskName '{name}'; '{{0}}, last result 0x{{1:X8}}' -f $task.State, ($task | Get-ScheduledTaskInfo).LastTaskResult"
                ))
            } else {
                state(&name)
            };
            bail!(
                "Worker heartbeat timeout for {name} ({})",
                status.unwrap_or_else(|e| e.to_string())
            );
        }
        std::thread::sleep(Duration::from_secs(1));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stop_observes_an_assignment_in_progress_before_stopping_any_service() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path();
        let cfg = Config {
            host: "test".into(),
            slots: 2,
            pool: "test".into(),
            url: "https://localhost".into(),
            cache_url: String::new(),
        };
        for n in 1..=2 {
            fs::create_dir_all(slot::dir(root, n)).unwrap();
        }
        let second = slot::dir(root, 2);
        let in_flight = lock(&second, "admission.lock").unwrap();
        std::thread::scope(|scope| {
            let stopping = scope.spawn(|| stop(root, &cfg, false));
            fs::write(second.join(".scheduler-lease"), b"running job").unwrap();
            drop(in_flight);
            assert!(
                stopping
                    .join()
                    .unwrap()
                    .unwrap_err()
                    .to_string()
                    .contains("Slot 2 holds a runner lease")
            );
        });
        // The idle slot must be able to take new work after the refusal.
        let _idle = lock(&slot::dir(root, 1), "admission.lock").unwrap();
        assert_eq!(
            fs::read(second.join(".scheduler-lease")).unwrap(),
            b"running job"
        );
    }
}
