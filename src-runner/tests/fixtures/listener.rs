//! Test runner. Its child holds a socket so the test can observe termination.
use std::{env, io::Write, net::TcpStream, process::Command, thread, time::Duration};
fn main() {
    if env::args().nth(1).as_deref() == Some("child") {
        let mut socket =
            TcpStream::connect(env::var("ACTIONS_RUNNER_INPUT_JITCONFIG").unwrap()).unwrap();
        socket.write_all(b"ready").unwrap();
        thread::sleep(Duration::from_secs(300));
    } else {
        let root = std::path::PathBuf::from(env::var_os("CI_RUNNER_ROOT").unwrap());
        let checkout = root.join("_work/example/example");
        std::fs::create_dir_all(&checkout).unwrap();
        for hook in [
            "ACTIONS_RUNNER_HOOK_JOB_STARTED",
            "ACTIONS_RUNNER_HOOK_JOB_COMPLETED",
        ] {
            std::fs::write(checkout.join("old"), b"old").unwrap();
            let mut command = if cfg!(windows) {
                let mut command = Command::new("pwsh");
                command.args(["-NoProfile", "-File"]);
                command
            } else {
                Command::new("sh")
            };
            assert!(
                command
                    .arg(env::var_os(hook).unwrap())
                    .env("GITHUB_WORKSPACE", &checkout)
                    .current_dir(&checkout)
                    .status()
                    .unwrap()
                    .success()
            );
            assert!(!checkout.join("old").exists());
        }
        Command::new(env::current_exe().unwrap())
            .arg("child")
            .status()
            .unwrap();
    }
}
