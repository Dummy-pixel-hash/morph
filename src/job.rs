//! Windows process-tree lifetime and committed-memory controls.
use std::{
    ffi::c_void,
    process::{Command, ExitStatus},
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
}

impl Drop for Job {
    fn drop(&mut self) {
        unsafe {
            CloseHandle(self.0);
        }
    }
}

/// Creation-time job assignment and explicit standard-handle inheritance.
/// This is a lifetime/resource control, not a guest security boundary.
pub fn run(
    command: &mut Command,
    memory_mib: u64,
    storage_dir: &std::path::Path,
    tpm: Option<crate::process::TpmPipes>,
    dynamic: Option<&crate::storage::dynamic::Disk>,
) -> std::io::Result<ExitStatus> {
    match dynamic {
        Some(disk) => disk.admit(storage_dir),
        None if crate::storage::is_system_lab(storage_dir) => {
            Err("System reserve requires a guarded sparse disk".into())
        }
        None => crate::storage::check_space(storage_dir, 0),
    }
    .map_err(std::io::Error::other)?;
    let check_storage = || match dynamic {
        Some(disk) => disk.check_running(storage_dir),
        None => crate::storage::check_space(storage_dir, 0),
    };
    let job = Job::create(memory_mib)?;
    let child = crate::process::spawn(command, job.0, tpm)?;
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
        if let Err(error) = check_storage() {
            drop(job);
            let _ = child.wait();
            return Err(std::io::Error::other(format!(
                "VM stopped by host storage reserve watchdog: {error}"
            )));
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
        let shell = std::path::PathBuf::from(std::env::var_os("SystemRoot").unwrap())
            .join("System32/WindowsPowerShell/v1.0/powershell.exe");
        let mut command = Command::new(shell);
        command.args([
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "Start-Sleep -Seconds 30",
        ]);
        let child = crate::process::spawn(&mut command, job.0, None).unwrap();
        drop(job);
        for _ in 0..100 {
            if child.try_wait().unwrap().is_some() {
                return;
            }
            std::thread::sleep(std::time::Duration::from_millis(20));
        }
        panic!("Job close did not terminate child within two seconds");
    }
}
