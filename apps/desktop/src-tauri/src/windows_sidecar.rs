//! Keep the PyInstaller launcher and all descendants in one private job.
//! Closing the writer allows normal FastAPI shutdown and extraction cleanup.
//! If that fails, dropping the non-inherited job handle reaps the entire tree.
use std::io;
use std::mem::size_of;
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
use std::os::windows::process::{ChildExt, CommandExt};
use std::process::{Child, Command, Stdio};
use std::ptr::null;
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
        Ok(Self { child, job })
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
}
