use anyhow::{Context, Result, bail, ensure};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{
    env, fs,
    io::{self, Write},
    path::{Path, PathBuf},
    process::Command,
    time::Duration,
};
use uuid::Uuid;
mod cli;
use clap::Parser;
use cli::{Action, Cli};
mod service;
mod slot;
mod upgrade;
fn exe() -> String {
    format!("ospl-worker{}", env::consts::EXE_SUFFIX)
}
fn home() -> Result<PathBuf> {
    env::home_dir().context("CI account home is unavailable")
}
fn base() -> Result<PathBuf> {
    Ok(match env::consts::OS {
        "windows" => PathBuf::from(env::var_os("LOCALAPPDATA").context("LOCALAPPDATA")?),
        "macos" => home()?.join("Library/Application Support"),
        _ => home()?.join(".local/share"),
    }
    .join("OpenSpeleo/worker"))
}
fn pool() -> Result<&'static str> {
    match (env::consts::OS, env::consts::ARCH) {
        ("windows", "x86_64") => Ok("ospl-windows-x64"),
        ("macos", "aarch64") => Ok("ospl-macos-arm64"),
        ("linux", "x86_64") => Ok("ospl-linux-x64"),
        _ => bail!("Unsupported worker platform"),
    }
}
fn run(c: &mut Command) -> Result<String> {
    let o = c
        .output()
        .with_context(|| format!("launch {:?}", c.get_program()))?;
    ensure!(
        o.status.success(),
        "{:?}: {}",
        c.get_program(),
        String::from_utf8_lossy(&o.stderr)
    );
    Ok(String::from_utf8_lossy(&o.stdout).trim().to_owned())
}
fn digest(b: &[u8]) -> String {
    format!("{:x}", Sha256::digest(b))
}
fn agent(dir: &Path, role: &str) -> Result<ureq::Agent> {
    use ureq::tls::*;
    let cert = Certificate::from_pem(&fs::read(dir.join(format!("{role}.pem")))?)?;
    let key = PrivateKey::from_pem(&fs::read(dir.join(format!("{role}-key.pem")))?)?;
    let ca = Certificate::from_pem(&fs::read(dir.join("server-ca.pem"))?)?;
    Ok(ureq::Agent::config_builder()
        .https_only(true)
        .max_redirects(0)
        .timeout_global(Some(Duration::from_secs(60)))
        .tls_config(
            TlsConfig::builder()
                .root_certs(RootCerts::new_with_certs(&[ca]))
                .client_cert(Some(ClientCert::new_with_certs(&[cert], key)))
                .build(),
        )
        .build()
        .into())
}
#[derive(Serialize, Deserialize, Clone)]
struct Config {
    pool: String,
    url: String,
    cache_url: String,
    #[serde(default)]
    host: String,
    #[serde(default)]
    slots: u32,
}
impl Config {
    fn load(dir: &Path) -> Result<Self> {
        let cfg: Self = serde_json::from_slice(&fs::read(dir.join("worker.json"))?)?;
        ensure!(
            cfg.host.len() <= 63
                && cfg
                    .host
                    .bytes()
                    .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'-'),
            "Invalid worker name"
        );
        ensure!(cfg.url.starts_with("https://"), "Scheduler must use HTTPS");
        Ok(cfg)
    }
}
fn lock(dir: &Path, name: &str) -> Result<fs::File> {
    let f = fs::OpenOptions::new()
        .create(true)
        .truncate(false)
        .write(true)
        .read(true)
        .open(dir.join(name))?;
    f.try_lock()
        .context("Another worker operation is running")?;
    Ok(f)
}
fn machine() -> Result<String> {
    if cfg!(windows) {
        let data = service::ps(
            "([string](Get-CimInstance Win32_ComputerSystemProduct).UUID) + '/' + (Get-ItemProperty 'HKLM:\\SOFTWARE\\Microsoft\\Cryptography').MachineGuid",
        )?;
        let (fw, id) = data.split_once('/').context("Missing machine identity")?;
        let fw = Uuid::parse_str(fw)?;
        let id = Uuid::parse_str(id)?;
        return Ok(format!(
            "win:{}",
            digest(
                &[
                    b"OpenSpeleo Windows installation\0".as_slice(),
                    id.as_bytes(),
                    fw.as_bytes()
                ]
                .concat()
            ),
        ));
    }
    if cfg!(target_os = "macos") {
        let o = run(Command::new("ioreg").args(["-rd1", "-c", "IOPlatformExpertDevice"]))?;
        let line = o
            .lines()
            .find(|s| s.contains("\"IOPlatformUUID\""))
            .context("Missing hardware UUID")?;
        let id = Uuid::parse_str(
            line.split('=')
                .next_back()
                .unwrap()
                .trim()
                .trim_matches('"'),
        )?;
        return Ok(digest(
            &[b"OpenSpeleo scheduler machine\0".as_slice(), id.as_bytes()].concat(),
        ));
    }
    Ok(digest(
        format!(
            "OpenSpeleo Linux installation\0{}",
            fs::read_to_string("/etc/machine-id")?.trim()
        )
        .as_bytes(),
    ))
}
fn prompt(label: &str) -> Result<String> {
    print!("{label}");
    io::stdout().flush()?;
    let mut v = String::new();
    io::stdin().read_line(&mut v)?;
    Ok(v.trim().to_owned())
}
fn install(root: &Path) -> Result<()> {
    let kit = env::current_exe()?.parent().unwrap().to_owned();
    let mut cfg = Config::load(&kit)?;
    ensure!(cfg.pool == pool()?, "Download the kit for this platform");
    let pending = root.join("install-pending");
    if root.join("worker.json").exists() {
        ensure!(pending.is_file(), "Already installed. Use update.");
        let installed = Config::load(root)?;
        ensure!(
            cfg.url == installed.url && cfg.pool == installed.pool,
            "Use the original kit to resume installation"
        );
        return finish_install(root, &installed);
    }
    service::check_service_conflicts()?;
    let role = if cfg.host.is_empty() {
        cfg.host = prompt("Machine name: ")?.to_lowercase();
        let v = prompt("Number of processes [2]: ")?;
        cfg.slots = if v.is_empty() { 2 } else { v.parse()? };
        "enroll"
    } else {
        "host"
    };
    ensure!((1..=64).contains(&cfg.slots), "Expected 1–64 slots");
    let claim_path = root.join("enrollment-claim");
    if !claim_path.exists() {
        fs::write(
            &claim_path,
            format!("{}{}", Uuid::new_v4().simple(), Uuid::new_v4().simple()),
        )?
    }
    let enrollment = serde_json::json!({
        "host": cfg.host, "pool": cfg.pool, "slots": cfg.slots,
        "machine": machine()?, "claim": fs::read_to_string(claim_path)?,
    });
    let enroll_url = format!("{}/v1/hosts/enroll", cfg.url);
    let cred: serde_json::Value = agent(&kit, role)?
        .post(&enroll_url)
        .send_json(enrollment)
        .with_context(|| format!("Enrolling worker at {enroll_url}"))?
        .body_mut()
        .read_json()?;
    for (name, key) in [("host.pem", "cert"), ("host-key.pem", "key")] {
        fs::write(
            root.join(name),
            cred[key].as_str().context("Missing issued credentials")?,
        )?
    }
    for f in ["server-ca.pem", "worker-commit", "ci-runner-packages.json"] {
        fs::copy(kit.join(f), root.join(f))?;
    }
    fs::copy(env::current_exe()?, root.join(exe()))?;
    fs::write(pending, b"")?;
    fs::write(root.join("worker.json"), serde_json::to_vec(&cfg)?)?;
    finish_install(root, &cfg)
}
fn finish_install(root: &Path, cfg: &Config) -> Result<()> {
    let since = std::time::SystemTime::now();
    for n in 1..=cfg.slots {
        let ready = slot::dir(root, n).join(".provisioned");
        if !ready.exists() {
            slot::provision(root, n, cfg)?;
            fs::write(&ready, b"")?;
        }
        service::register(root, cfg, n)?;
    }
    service::healthy(root, cfg, since)?;
    fs::remove_file(root.join("install-pending"))?;
    Ok(())
}
fn main() -> Result<()> {
    let action = Cli::parse().command;
    let root = base()?;
    match &action {
        Action::CleanWorkspace => return slot::clean_workspace(),
        Action::RunSlot { slot } => {
            return slot::serve(
                env::current_exe()?
                    .parent()
                    .context("Installed directory")?,
                *slot,
            );
        }
        Action::Update(opts) => return upgrade::handoff(&root, "apply-update", opts.force),
        Action::Uninstall => return upgrade::handoff(&root, "remove-installation", false),
        _ => {}
    }
    fs::create_dir_all(&root)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(&root, fs::Permissions::from_mode(0o700))?;
    }
    let installed = root.join(exe());
    if matches!(action, Action::Start | Action::Status | Action::Stop(_))
        && installed.is_file()
        && installed.canonicalize()? != env::current_exe()?.canonicalize()?
    {
        let status = Command::new(installed)
            .args(env::args_os().skip(1))
            .status()?;
        std::process::exit(status.code().unwrap_or(1));
    }
    let _guard = lock(
        root.parent().context("Worker data directory")?,
        "worker-maintenance.lock",
    )?;
    if matches!(action, Action::Install) {
        return install(&root);
    }
    let cfg = Config::load(&root).context("No installed worker configuration")?;
    match action {
        Action::Start => service::start(&root, &cfg),
        Action::Status => service::status(&root, &cfg),
        Action::Stop(opts) => service::stop(&root, &cfg, opts.force),
        Action::ApplyUpdate(opts) => upgrade::stage(&root, &cfg, opts.force),
        Action::RemoveInstallation => upgrade::uninstall(&root, &cfg),
        _ => unreachable!(),
    }
}
