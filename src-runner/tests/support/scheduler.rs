//! Loopback mTLS peer for testing the worker's side of the scheduler protocol.
use anyhow::Result;
use axum::{
    Json, Router,
    body::Bytes,
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::{delete, get, post},
};
use axum_server::tls_rustls::RustlsConfig;
use rcgen::{BasicConstraints, CertificateParams, CertifiedIssuer, DnType, IsCa, KeyPair};
use rustls::{
    RootCertStore, ServerConfig, pki_types::PrivatePkcs8KeyDer, server::WebPkiClientVerifier,
};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    fs,
    io::{Cursor, Write},
    net::TcpListener,
    path::Path as FilePath,
    sync::{Arc, Mutex},
};
use tokio::runtime::Runtime;
use zip::{ZipWriter, write::SimpleFileOptions};

#[derive(Default)]
pub struct SchedulerState {
    pub host: Option<String>,
    pub assignment: Option<String>,
    pub bundle: Bytes,
    owner: Option<String>,
    pub confirmed: Vec<bool>,
}

#[derive(Clone)]
struct Peer {
    state: Arc<Mutex<SchedulerState>>,
    credentials: Value,
}

async fn enroll(State(peer): State<Peer>, Json(request): Json<Value>) -> Json<Value> {
    peer.state.lock().unwrap().host = request["host"].as_str().map(str::to_owned);
    Json(peer.credentials)
}

async fn sync(State(peer): State<Peer>, Json(report): Json<Value>) -> Response {
    let mut state = peer.state.lock().unwrap();
    if report["available"] == true
        && state.owner.is_none()
        && let Some(jit) = state.assignment.take()
    {
        return Json(json!({"jit":jit,"lease":"test-job"})).into_response();
    }
    StatusCode::NO_CONTENT.into_response()
}

async fn update(State(peer): State<Peer>, headers: HeaderMap) -> Response {
    let mut state = peer.state.lock().unwrap();
    let Some(id) = headers.get("X-Update-ID").and_then(|h| h.to_str().ok()) else {
        return StatusCode::BAD_REQUEST.into_response();
    };
    if state.owner.is_some() {
        return StatusCode::CONFLICT.into_response();
    }
    state.owner = Some(id.into());
    state.bundle.clone().into_response()
}

async fn confirm(
    State(peer): State<Peer>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> StatusCode {
    let mut state = peer.state.lock().unwrap();
    if body["machine"].as_str().is_none()
        || headers.get("X-Update-ID").and_then(|v| v.to_str().ok()) != state.owner.as_deref()
    {
        return StatusCode::BAD_REQUEST;
    }
    state
        .confirmed
        .push(headers.get("X-Worker-Force").is_some_and(|h| h == "1"));
    StatusCode::NO_CONTENT
}

async fn release(State(peer): State<Peer>, headers: HeaderMap) -> StatusCode {
    let mut state = peer.state.lock().unwrap();
    if headers.get("X-Update-ID").and_then(|v| v.to_str().ok()) != state.owner.as_deref() {
        return StatusCode::CONFLICT;
    }
    state.owner = None;
    StatusCode::NO_CONTENT
}

async fn unregister(State(peer): State<Peer>, Path(host): Path<String>) -> StatusCode {
    let mut state = peer.state.lock().unwrap();
    if state.host.as_deref() != Some(&host) {
        return StatusCode::NOT_FOUND;
    }
    state.host = None;
    StatusCode::NO_CONTENT
}

pub struct Scheduler {
    pub state: Arc<Mutex<SchedulerState>>,
    // Dropping the runtime shuts down both loopback listeners.
    _runtime: Runtime,
    url: String,
    catalog: Vec<u8>,
    ca: String,
    enrollment: (String, String),
    host: (String, String),
    pool: &'static str,
}

impl Scheduler {
    pub fn start(package: Vec<u8>, pool: &'static str, key: &str) -> Result<Self> {
        let runtime = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .build()?;
        let (assets, scheduler) = (
            TcpListener::bind("127.0.0.1:0")?,
            TcpListener::bind("127.0.0.1:0")?,
        );
        assets.set_nonblocking(true)?;
        scheduler.set_nonblocking(true)?;
        let url = format!("https://{}", scheduler.local_addr()?);
        let catalog = serde_json::to_vec(
            &json!({(key):{"url":format!("http://{}/runner",assets.local_addr()?),"sha256":format!("{:x}",Sha256::digest(&package))}}),
        )?;
        let mut params = CertificateParams::default();
        params
            .distinguished_name
            .push(DnType::CommonName, "Worker test CA");
        params.is_ca = IsCa::Ca(BasicConstraints::Unconstrained);
        let ca = CertifiedIssuer::self_signed(params, KeyPair::generate()?)?;
        let issue = |name: &str| -> Result<_> {
            let key = KeyPair::generate()?;
            let mut params = CertificateParams::new(vec![name.into()])?;
            params.distinguished_name.push(DnType::CommonName, name);
            Ok((params.signed_by(&key, &ca)?, key))
        };
        let (server, keypair) = issue("127.0.0.1")?;
        let client = |name| -> Result<_> {
            let (cert, key) = issue(name)?;
            Ok((cert.pem(), key.serialize_pem()))
        };
        let enrollment = client("enrollment")?;
        let host = client("worker")?;
        let mut roots = RootCertStore::empty();
        roots.add(ca.der().clone())?;
        let config = ServerConfig::builder()
            .with_client_cert_verifier(WebPkiClientVerifier::builder(Arc::new(roots)).build()?)
            .with_single_cert(
                vec![server.der().clone()],
                PrivatePkcs8KeyDer::from(keypair.serialize_der()).into(),
            )?;
        let state = Arc::new(Mutex::new(SchedulerState::default()));
        let router = Router::new()
            .route("/v1/hosts/enroll", post(enroll))
            .route("/v1/slots/sync", post(sync))
            .route(
                "/v1/hosts/update",
                post(update).patch(confirm).delete(release),
            )
            .route("/v1/hosts/{host}/registration", delete(unregister))
            .with_state(Peer {
                state: state.clone(),
                credentials: json!({"cert":host.0,"key":host.1}),
            });
        let package = Bytes::from(package);
        let downloads = Router::new().route("/runner", get(move || async move { package }));
        {
            let _entered = runtime.enter();
            let https = axum_server::from_tcp_rustls(
                scheduler,
                RustlsConfig::from_config(Arc::new(config)),
            )?;
            let http = axum_server::from_tcp(assets)?;
            runtime.spawn(https.serve(router.into_make_service()));
            runtime.spawn(http.serve(downloads.into_make_service()));
        }
        Ok(Self {
            _runtime: runtime,
            state,
            url,
            catalog,
            ca: ca.pem(),
            enrollment,
            host,
            pool,
        })
    }
    fn config(&self) -> Value {
        json!({"pool":self.pool,"url":self.url,"cache_url":"http://127.0.0.1:5000/"})
    }
    pub fn write_kit(&self, kit: &FilePath) -> Result<()> {
        fs::write(kit.join("server-ca.pem"), &self.ca)?;
        fs::write(kit.join("enroll.pem"), &self.enrollment.0)?;
        fs::write(kit.join("enroll-key.pem"), &self.enrollment.1)?;
        fs::write(kit.join("worker.json"), serde_json::to_vec(&self.config())?)?;
        fs::write(kit.join("ci-runner-packages.json"), &self.catalog)?;
        fs::write(kit.join("worker-commit"), "a".repeat(40))?;
        Ok(())
    }
    pub fn publish(&self, host: &str, name: &str, binary: &[u8], revision: &str) -> Result<()> {
        let mut config = self.config();
        config["host"] = host.into();
        config["slots"] = 1.into();
        let settings = serde_json::to_vec(&config)?;
        let hash = format!("{:x}", Sha256::digest(binary));
        let mut zip = ZipWriter::new(Cursor::new(Vec::new()));
        for (path, data) in [
            (name, binary),
            ("binary.sha256", hash.as_bytes()),
            ("worker.json", &settings),
            ("ci-runner-packages.json", &self.catalog),
            ("server-ca.pem", self.ca.as_bytes()),
            ("host.pem", self.host.0.as_bytes()),
            ("host-key.pem", self.host.1.as_bytes()),
            ("worker-commit", revision.as_bytes()),
        ] {
            zip.start_file(path, SimpleFileOptions::default())?;
            zip.write_all(data)?;
        }
        self.state.lock().unwrap().bundle = zip.finish()?.into_inner().into();
        Ok(())
    }
}
