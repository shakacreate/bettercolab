//! Keep the PyInstaller launcher and all descendants in one private job.
//! Closing the writer allows normal FastAPI shutdown and extraction cleanup.
//! If that fails, dropping the non-inherited job handle reaps the entire tree.
use std::io::{self, BufRead, BufReader, Read};
use std::mem::size_of;
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
use std::os::windows::process::{ChildExt, CommandExt};
use std::process::{Child, Command, Stdio};
use std::ptr::null;
use std::sync::{Arc, OnceLock};
use windows_sys::Win32::Foundation::WAIT_OBJECT_0;
use windows_sys::Win32::System::JobObjects::{
    AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
    SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
};
use windows_sys::Win32::System::Threading::{
    ResumeThread, WaitForSingleObject, CREATE_NO_WINDOW, CREATE_SUSPENDED,
};

pub struct Sidecar {
    child: Child,
    job: OwnedHandle,
    startup: Arc<OnceLock<Result<u16, &'static str>>>,
}

fn read_startup(pipe: impl Read) -> Result<u16, &'static str> {
    let mut line = String::new();
    let mut input = BufReader::new(pipe.take(64));
    if input.read_line(&mut line).is_err() || !line.ends_with('\n') {
        return Err("sidecar-no-handshake");
    }
    match line.trim_end_matches(['\r', '\n']) {
        "BC_DUPLICATE" => Err("sidecar-duplicate"),
        "BC_BUSY" => Err("sidecar-port-busy"),
        "BC_DENIED" => Err("sidecar-port-denied"),
        "BC_BIND_FAILED" => Err("sidecar-bind-failed"),
        other => other
            .strip_prefix("BC_READY ")
            .filter(|s| s.bytes().all(|b| b.is_ascii_digit()))
            .and_then(|s| s.parse::<u16>().ok())
            .filter(|p| *p >= 1024)
            .ok_or("sidecar-no-handshake"),
    }
}

fn new_job() -> io::Result<OwnedHandle> {
    // SAFETY: unnamed job, default security, no handle inheritance. Transfer
    // the single owning handle to Rust immediately after checking for failure.
    let raw = unsafe { CreateJobObjectW(null(), null()) };
    if raw.is_null() {
        return Err(io::Error::last_os_error());
    }
    let job = unsafe { OwnedHandle::from_raw_handle(raw) };
    let mut info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
    // SAFETY: info is initialized and lives through this synchronous call.
    let ok = unsafe {
        SetInformationJobObject(
            job.as_raw_handle(),
            JobObjectExtendedLimitInformation,
            (&raw const info).cast(),
            size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
        )
    };
    if ok == 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(job)
}

fn exited(child: &Child, millis: u32) -> bool {
    // SAFETY: the borrowed child keeps its process handle valid for the wait.
    unsafe { WaitForSingleObject(child.as_raw_handle(), millis) == WAIT_OBJECT_0 }
}

impl Sidecar {
    pub fn spawn(cmd: &mut Command) -> io::Result<Self> {
        let job = new_job()?;
        let mut child = cmd
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .creation_flags(CREATE_NO_WINDOW | CREATE_SUSPENDED)
            .spawn()?;
        // SAFETY: both handles remain owned and live. Assign before allowing
        // the bootloader to start Python, so no child can escape the job.
        let assigned =
            unsafe { AssignProcessToJobObject(job.as_raw_handle(), child.as_raw_handle()) };
        if assigned == 0
            || unsafe { ResumeThread(child.main_thread_handle().as_raw_handle()) } == u32::MAX
        {
            let err = io::Error::last_os_error();
            let _ = child.kill();
            return Err(err);
        }
        let mut pipe = child.stdout.take().expect("piped sidecar stdout");
        let startup = Arc::new(OnceLock::new());
        let signal = Arc::clone(&startup);
        std::thread::Builder::new()
            .name("sidecar-ready".into())
            .spawn(move || {
                let _ = signal.set(read_startup(&mut pipe));
                // Keep draining without collecting logs or blocking the child.
                let _ = io::copy(&mut pipe, &mut io::sink());
            })?;
        Ok(Self {
            child,
            job,
            startup,
        })
    }

    pub fn port(&self) -> Result<Option<u16>, &'static str> {
        match self.startup.get() {
            Some(Err(reason)) => Err(reason),
            Some(Ok(_)) if exited(&self.child, 0) => Err("sidecar-exited-early"),
            Some(Ok(port)) => Ok(Some(*port)),
            None => Ok(None),
        }
    }

    pub fn stop(self) -> &'static str {
        self.stop_with_timeout(3000)
    }

    fn stop_with_timeout(mut self, millis: u32) -> &'static str {
        drop(self.child.stdin.take());
        if exited(&self.child, millis) {
            return match self.child.try_wait() {
                Ok(Some(s)) if s.success() => "sidecar-exited",
                _ => "sidecar-exit-error",
            };
        }
        drop(self.job);
        if exited(&self.child, 1000) {
            "sidecar-forced"
        } else {
            "sidecar-exit-unconfirmed"
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{Duration, Instant};

    #[test]
    fn only_a_complete_ready_line_allows_startup() {
        assert_eq!(read_startup(&b"BC_READY 8765\r\n"[..]), Ok(8765));
        for (line, reason) in [
            ("BC_DUPLICATE\n", "sidecar-duplicate"),
            ("BC_READY 80\n", "sidecar-no-handshake"),
            ("BC_READY 65536\n", "sidecar-no-handshake"),
            ("BC_READY 8765/foo\n", "sidecar-no-handshake"),
            ("BC_BUSY\n", "sidecar-port-busy"),
            ("BC_DENIED\r\n", "sidecar-port-denied"),
            ("BC_BIND_FAILED\n", "sidecar-bind-failed"),
            ("BC_READY", "sidecar-no-handshake"),
            ("unexpected\nBC_READY\n", "sidecar-no-handshake"),
            ("", "sidecar-no-handshake"),
        ] {
            assert_eq!(read_startup(line.as_bytes()), Err(reason));
        }
    }

    fn fixture(mode: &str) -> Sidecar {
        let mut cmd = Command::new(std::env::current_exe().unwrap());
        cmd.args([
            "--exact",
            "windows_sidecar::tests::child_fixture",
            "--nocapture",
        ])
        .env("BC_TEST_CHILD", mode)
        .stdout(Stdio::null());
        Sidecar::spawn(&mut cmd).unwrap()
    }

    #[test]
    fn child_fixture() {
        match std::env::var("BC_TEST_CHILD").as_deref() {
            Ok("pipe") => {
                io::copy(&mut io::stdin(), &mut io::sink()).unwrap();
            }
            Ok("hang") => std::thread::sleep(Duration::from_secs(20)),
            _ => {}
        }
    }

    #[test]
    fn clean_exit_by_pipe() {
        let child = fixture("pipe");
        assert!(!exited(&child.child, 50));
        assert_eq!(child.stop(), "sidecar-exited");
    }

    #[test]
    fn unresponsive_child_cannot_block_exit() {
        let child = fixture("hang");
        let t = Instant::now();
        assert_eq!(child.stop_with_timeout(100), "sidecar-forced");
        assert!(t.elapsed() < Duration::from_secs(3));
    }

    #[test]
    #[ignore = "requires the frozen Win64 backend and loopback access"]
    fn frozen_backend_startup() {
        use std::io::Write;
        use std::net::{TcpListener, TcpStream};

        let home = tempfile::tempdir().unwrap();
        let binary = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("binaries/bettercolab-backend-x86_64-pc-windows-msvc.exe");
        let held = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let addr = held.local_addr().unwrap();
        let launch = |auto_port| {
            let mut cmd = Command::new(&binary);
            if auto_port {
                cmd.arg("--desktop-auto-port");
            }
            cmd.current_dir(home.path())
                .args(["--desktop-stdin", "--port", &addr.port().to_string()])
                .env("PYTHON_KEYRING_BACKEND", "keyring.backends.null.Keyring")
                .env_remove("BETTERCOLAB_GOOGLE_OAUTH_CONFIG")
                .env_remove("BETTERCOLAB_CATALOG_PATH");
            for key in [
                "HOME",
                "USERPROFILE",
                "APPDATA",
                "LOCALAPPDATA",
                "TEMP",
                "TMP",
                "TMPDIR",
            ] {
                cmd.env(key, home.path());
            }
            let child = Sidecar::spawn(&mut cmd).unwrap();
            let start = Instant::now();
            while child.port() == Ok(None) {
                assert!(start.elapsed() < Duration::from_secs(30), "startup timeout");
                std::thread::sleep(Duration::from_millis(50));
            }
            child
        };

        let blocked = launch(false);
        assert!(matches!(
            blocked.port(),
            Err("sidecar-port-busy" | "sidecar-port-denied")
        ));
        assert_eq!(blocked.stop(), "sidecar-exit-error");
        assert!(!home.path().join(".bettercolab").exists());
        let check_health = |addr: std::net::SocketAddr| {
            let timeout = Duration::from_secs(5);
            let mut conn = TcpStream::connect_timeout(&addr, timeout).unwrap();
            conn.set_read_timeout(Some(timeout)).unwrap();
            write!(
                conn,
                "GET /api/v1/health HTTP/1.1\r\nHost: {addr}\r\nConnection: close\r\n\r\n"
            )
            .unwrap();
            let mut response = String::new();
            conn.read_to_string(&mut response).unwrap();
            assert!(response.starts_with("HTTP/1.1 200 "));
            let (_, body) = response.split_once("\r\n\r\n").unwrap();
            let health: serde_json::Value = serde_json::from_str(body).unwrap();
            assert_eq!(health["status"], "ok");
            assert_eq!(health["version"], env!("CARGO_PKG_VERSION"));
        };
        let fallback = launch(true);
        let mut alternate = addr;
        alternate.set_port(fallback.port().unwrap().unwrap());
        assert_ne!(alternate, addr);
        let duplicate = launch(true);
        assert_eq!(duplicate.port(), Err("sidecar-duplicate"));
        assert_eq!(duplicate.stop(), "sidecar-exit-error");
        check_health(alternate);
        assert_eq!(fallback.stop(), "sidecar-exited");
        drop(TcpListener::bind(alternate).unwrap());
        held.set_nonblocking(true).unwrap();
        assert_eq!(held.accept().unwrap_err().kind(), io::ErrorKind::WouldBlock);
        drop(held);
        for _ in 0..2 {
            let backend = launch(true);
            assert_eq!(backend.port(), Ok(Some(addr.port())));
            check_health(addr);
            assert_eq!(backend.stop(), "sidecar-exited");
            drop(TcpListener::bind(addr).unwrap());
        }
    }
}
