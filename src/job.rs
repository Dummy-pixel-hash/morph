//! Windows process-tree lifetime and committed-memory controls.
use std::{
    ffi::c_void,
    os::windows::io::AsRawHandle,
    process::{Child, Command, ExitStatus},
    ptr,
};

type Handle = *mut c_void;

#[repr(C)]
struct BasicLimits {
    process_time: i64,
    job_time: i64,
    flags: u32,
    minimum_working_set: usize,
    maximum_working_set: usize,
    active_processes: u32,
    affinity: usize,
    priority: u32,
    scheduling: u32,
}

#[repr(C)]
struct ExtendedLimits {
    basic: BasicLimits,
    io_counters: [u64; 6],
    process_memory_limit: usize,
    job_memory_limit: usize,
    peak_process_memory: usize,
    peak_job_memory: usize,
}

#[link(name = "kernel32")]
unsafe extern "system" {
    fn CreateJobObjectW(attributes: *const c_void, name: *const u16) -> Handle;
    fn SetInformationJobObject(job: Handle, class: i32, info: *const c_void, length: u32) -> i32;
    fn AssignProcessToJobObject(job: Handle, process: Handle) -> i32;
    fn CloseHandle(handle: Handle) -> i32;
}

const EXTENDED_LIMIT_INFORMATION: i32 = 9;
const LIMIT_JOB_MEMORY: u32 = 0x200;
const KILL_ON_JOB_CLOSE: u32 = 0x2000;

struct Job(Handle);

impl Job {
    fn create(memory_mib: u64) -> std::io::Result<Self> {
        let bytes = memory_mib
            .checked_mul(1024 * 1024)
            .and_then(|n| usize::try_from(n).ok())
            .filter(|n| *n != 0)
            .ok_or_else(|| {
                std::io::Error::new(std::io::ErrorKind::InvalidInput, "Invalid job memory limit")
            })?;
        let handle = unsafe { CreateJobObjectW(ptr::null(), ptr::null()) };
        if handle.is_null() {
            return Err(std::io::Error::last_os_error());
        }
        let job = Self(handle);
        // The ABI consists entirely of integer fields; an all-zero value is valid.
        let mut limits: ExtendedLimits = unsafe { std::mem::zeroed() };
        limits.basic.flags = KILL_ON_JOB_CLOSE | LIMIT_JOB_MEMORY;
        limits.job_memory_limit = bytes;
        if unsafe {
            SetInformationJobObject(
                job.0,
                EXTENDED_LIMIT_INFORMATION,
                (&limits as *const ExtendedLimits).cast(),
                std::mem::size_of::<ExtendedLimits>() as u32,
            )
        } == 0
        {
            return Err(std::io::Error::last_os_error());
        }
        Ok(job)
    }

    fn attach(&self, child: &Child) -> std::io::Result<()> {
        if unsafe { AssignProcessToJobObject(self.0, child.as_raw_handle().cast()) } == 0 {
            Err(std::io::Error::last_os_error())
        } else {
            Ok(())
        }
    }
}

impl Drop for Job {
    fn drop(&mut self) {
        unsafe {
            CloseHandle(self.0);
        }
    }
}

/// The child is attached immediately after spawn. This is a lifetime/resource
/// control, not an atomic launch sandbox or a guest security boundary.
pub fn run(command: &mut Command, memory_mib: u64) -> std::io::Result<ExitStatus> {
    let job = Job::create(memory_mib)?;
    let mut child = command.spawn()?;
    if let Err(error) = job.attach(&child) {
        let _ = child.kill();
        let _ = child.wait();
        return Err(error);
    }
    // A low-frequency host reserve watchdog complements the commit limit.
    // Under sustained critical pressure terminate this VM only, not other apps.
    let mut low_samples = 0;
    loop {
        if let Some(status) = child.try_wait()? {
            return Ok(status);
        }
        match crate::resources::available_memory_mib() {
            Ok(free) if free < 512 => low_samples += 1,
            Ok(_) => low_samples = 0,
            Err(error) => {
                drop(job);
                let _ = child.wait();
                return Err(std::io::Error::other(format!(
                    "Host memory watchdog: {error}"
                )));
            }
        }
        if low_samples >= 3 {
            drop(job);
            let _ = child.wait();
            return Err(std::io::Error::other(
                "VM stopped after three consecutive critical host RAM samples (<512 MiB)",
            ));
        }
        std::thread::sleep(std::time::Duration::from_secs(1));
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn job_abi_and_limit_validation() {
        assert_eq!(std::mem::size_of::<BasicLimits>(), 64);
        assert_eq!(std::mem::size_of::<ExtendedLimits>(), 144);
        assert!(Job::create(0).is_err());
        assert!(Job::create(u64::MAX).is_err());
        assert!(Job::create(512).is_ok());
    }
    #[test]
    fn job_close_terminates_child() {
        let job = Job::create(512).unwrap();
        let mut child = Command::new("powershell.exe")
            .args([
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "Start-Sleep -Seconds 30",
            ])
            .spawn()
            .unwrap();
        if let Err(e) = job.attach(&child) {
            let _ = child.kill();
            let _ = child.wait();
            panic!("Job assignment failed: {e}");
        }
        drop(job);
        for _ in 0..100 {
            if child.try_wait().unwrap().is_some() {
                return;
            }
            std::thread::sleep(std::time::Duration::from_millis(20));
        }
        let _ = child.kill();
        let _ = child.wait();
        panic!("Job close did not terminate child within two seconds");
    }
}
