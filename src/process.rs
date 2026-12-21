//! Minimal Windows process creation for the inherited-stdio QEMU launcher.
//! Assign the job before the child's initial thread executes, without nightly Rust.
use std::{
    ffi::{OsStr, OsString, c_void},
    io,
    os::windows::{
        ffi::{OsStrExt, OsStringExt},
        io::AsRawHandle,
        process::ExitStatusExt,
    },
    process::{Command, ExitStatus},
    ptr,
};

pub type Handle = *mut c_void;

#[repr(C)]
struct StartupInfo {
    cb: u32,
    reserved: *mut u16,
    desktop: *mut u16,
    title: *mut u16,
    x: u32,
    y: u32,
    x_size: u32,
    y_size: u32,
    x_chars: u32,
    y_chars: u32,
    fill: u32,
    flags: u32,
    show: u16,
    reserved_len: u16,
    reserved2: *mut u8,
    stdin: Handle,
    stdout: Handle,
    stderr: Handle,
}

#[repr(C)]
struct StartupInfoEx {
    startup: StartupInfo,
    attrs: *mut c_void,
}

#[repr(C)]
struct ProcessInformation {
    process: Handle,
    thread: Handle,
    process_id: u32,
    thread_id: u32,
}

#[link(name = "kernel32")]
unsafe extern "system" {
    fn InitializeProcThreadAttributeList(
        list: *mut c_void,
        count: u32,
        flags: u32,
        size: *mut usize,
    ) -> i32;
    fn UpdateProcThreadAttribute(
        list: *mut c_void,
        flags: u32,
        attribute: usize,
        value: *mut c_void,
        size: usize,
        previous: *mut c_void,
        returned: *mut usize,
    ) -> i32;
    fn DeleteProcThreadAttributeList(list: *mut c_void);
    fn GetCurrentProcess() -> Handle;
    fn GetStdHandle(kind: u32) -> Handle;
    fn GetFileType(handle: Handle) -> u32;
    fn GetHandleInformation(handle: Handle, flags: *mut u32) -> i32;
    fn SetHandleInformation(handle: Handle, mask: u32, flags: u32) -> i32;
    fn DuplicateHandle(
        source_process: Handle,
        source: Handle,
        target_process: Handle,
        target: *mut Handle,
        access: u32,
        inherit: i32,
        options: u32,
    ) -> i32;
    fn CloseHandle(handle: Handle) -> i32;
    fn CreateProcessW(
        application: *const u16,
        command_line: *mut u16,
        process_attributes: *const c_void,
        thread_attributes: *const c_void,
        inherit_handles: i32,
        flags: u32,
        environment: *const c_void,
        directory: *const u16,
        startup: *mut StartupInfo,
        info: *mut ProcessInformation,
    ) -> i32;
    fn IsProcessInJob(process: Handle, job: Handle, result: *mut i32) -> i32;
    fn WaitForSingleObject(handle: Handle, milliseconds: u32) -> u32;
    fn GetExitCodeProcess(process: Handle, code: *mut u32) -> i32;
    fn TerminateProcess(process: Handle, code: u32) -> i32;
}

const HANDLE_LIST: usize = 0x0002_0002;
const JOB_LIST: usize = 0x0002_000d;
pub(crate) const CREATE_NO_WINDOW: u32 = 0x0800_0000;
const EXTENDED_STARTUPINFO_PRESENT: u32 = 0x0008_0000;
const CREATE_UNICODE_ENVIRONMENT: u32 = 0x0000_0400;
const STARTF_USESTDHANDLES: u32 = 0x100;

struct OwnedHandle(Handle);
impl Drop for OwnedHandle {
    fn drop(&mut self) {
        unsafe {
            CloseHandle(self.0);
        }
    }
}

/// Dedicated inherited anonymous pipes from the trusted lab controller. Keep
/// them out of qemu-check and all other subprocesses except the final VM.
pub struct TpmPipes([OwnedHandle; 2]);

impl TpmPipes {
    pub fn take(request: usize, reply: usize) -> io::Result<Self> {
        let pair = [request as Handle, reply as Handle];
        let invalid = || {
            io::Error::new(
                io::ErrorKind::InvalidInput,
                "Expected two distinct inherited TPM pipes",
            )
        };
        if request == reply || request == 0 || reply == 0 {
            return Err(invalid());
        }
        for handle in pair {
            let mut flags = 0;
            unsafe {
                if [-10, -11, -12]
                    .iter()
                    .any(|&id| GetStdHandle(id as u32) == handle)
                    || GetHandleInformation(handle, &mut flags) == 0
                    || flags & 1 == 0
                    || GetFileType(handle) != 3
                {
                    return Err(invalid());
                }
            }
        }
        let pipes = Self(pair.map(OwnedHandle));
        for handle in pair {
            if unsafe { SetHandleInformation(handle, 1, 0) } == 0 {
                return Err(io::Error::last_os_error());
            }
        }
        Ok(pipes)
    }
}

struct Attributes {
    data: Vec<usize>,
}
impl Attributes {
    fn new() -> io::Result<Self> {
        let mut size = 0;
        unsafe {
            InitializeProcThreadAttributeList(ptr::null_mut(), 2, 0, &mut size);
        }
        if size == 0 {
            return Err(io::Error::last_os_error());
        }
        let words = size.div_ceil(std::mem::size_of::<usize>());
        let mut data = vec![0usize; words];
        if unsafe { InitializeProcThreadAttributeList(data.as_mut_ptr().cast(), 2, 0, &mut size) }
            == 0
        {
            return Err(io::Error::last_os_error());
        }
        Ok(Self { data })
    }
    fn ptr(&mut self) -> *mut c_void {
        self.data.as_mut_ptr().cast()
    }
    fn set(&mut self, attribute: usize, handles: &mut [Handle]) -> io::Result<()> {
        if unsafe {
            UpdateProcThreadAttribute(
                self.ptr(),
                0,
                attribute,
                handles.as_mut_ptr().cast(),
                std::mem::size_of_val(handles),
                ptr::null_mut(),
                ptr::null_mut(),
            )
        } == 0
        {
            Err(io::Error::last_os_error())
        } else {
            Ok(())
        }
    }
}
impl Drop for Attributes {
    fn drop(&mut self) {
        unsafe {
            DeleteProcThreadAttributeList(self.ptr());
        }
    }
}

fn duplicate_stdio(kind: u32) -> io::Result<OwnedHandle> {
    let standard = unsafe { GetStdHandle(kind) };
    // A GUI launch may not have a standard handle. Supply NUL rather than
    // inheriting unrelated handles or passing an invalid standard handle.
    let fallback = if standard.is_null() || standard as isize == -1 {
        Some(
            std::fs::OpenOptions::new()
                .read(true)
                .write(true)
                .open("NUL")?,
        )
    } else {
        None
    };
    let source = fallback
        .as_ref()
        .map_or(standard, |f| f.as_raw_handle().cast());
    let process = unsafe { GetCurrentProcess() };
    let mut target = ptr::null_mut();
    if unsafe { DuplicateHandle(process, source, process, &mut target, 0, 1, 2) } == 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(OwnedHandle(target))
}

fn wide(value: &OsStr) -> io::Result<Vec<u16>> {
    let mut data: Vec<u16> = value.encode_wide().collect();
    if data.contains(&0) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "NUL in process argument",
        ));
    }
    data.push(0);
    Ok(data)
}

// Always quote using the Microsoft CRT argument parsing rules. Backslashes
// before embedded quotes and the final quote are doubled as appropriate.
fn quote(value: &OsStr, result: &mut Vec<u16>) -> io::Result<()> {
    result.push(34);
    let mut slashes = 0;
    for ch in value.encode_wide() {
        if ch == 0 {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "NUL in process argument",
            ));
        }
        if ch == 92 {
            slashes += 1;
            continue;
        }
        result.extend(std::iter::repeat_n(
            92,
            if ch == 34 { slashes * 2 + 1 } else { slashes },
        ));
        slashes = 0;
        result.push(ch);
    }
    result.extend(std::iter::repeat_n(92, slashes * 2));
    result.push(34);
    Ok(())
}

fn command_line(command: &Command, application: &OsStr) -> io::Result<Vec<u16>> {
    let mut result = Vec::new();
    quote(application, &mut result)?;
    for arg in command.get_args() {
        result.push(32);
        quote(arg, &mut result)?;
    }
    result.push(0);
    if result.len() > 32767 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "Process command line too long",
        ));
    }
    Ok(result)
}

// QEMU uses the executable path to locate data/config files and appends
// forward slashes. Verbatim Windows paths do not permit those separators.
// Keep canonical DOS drive paths for the executable and process directory.
fn dos_path(path: &OsStr) -> io::Result<OsString> {
    let units: Vec<u16> = path.encode_wide().collect();
    let units = if units.starts_with(&[92, 92, 63, 92]) {
        &units[4..]
    } else {
        &units[..]
    };
    if units.len() >= 260
        || units.len() < 3
        || units[1] != 58
        || units[2] != 92
        || !((65..=90).contains(&units[0]) || (97..=122).contains(&units[0]))
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "QEMU launch path must be a local DOS drive path shorter than MAX_PATH",
        ));
    }
    let ordinary = OsString::from_wide(units);
    if std::fs::canonicalize(path)? != std::fs::canonicalize(&ordinary)? {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "DOS path aliases a different file or directory",
        ));
    }
    Ok(ordinary)
}

pub struct Process(OwnedHandle);
impl Process {
    fn status(&self, timeout: u32) -> io::Result<Option<ExitStatus>> {
        match unsafe { WaitForSingleObject(self.0.0, timeout) } {
            0 => {
                let mut code = 0;
                if unsafe { GetExitCodeProcess(self.0.0, &mut code) } == 0 {
                    Err(io::Error::last_os_error())
                } else {
                    Ok(Some(ExitStatus::from_raw(code)))
                }
            }
            258 => Ok(None),
            _ => Err(io::Error::last_os_error()),
        }
    }
    pub fn try_wait(&self) -> io::Result<Option<ExitStatus>> {
        self.status(0)
    }
    pub fn wait(&self) -> io::Result<ExitStatus> {
        self.status(u32::MAX)?
            .ok_or_else(|| io::Error::other("Unexpected process wait timeout"))
    }
    fn terminate(&self) {
        unsafe {
            TerminateProcess(self.0.0, 1);
        }
    }
}

/// Only for MORPH's internally built command: absolute application path,
/// explicit argument list, inherited environment and standard streams.
pub fn spawn(command: &mut Command, job: Handle, tpm: Option<TpmPipes>) -> io::Result<Process> {
    if !std::path::Path::new(command.get_program()).is_absolute()
        || command.get_envs().next().is_some()
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "Job launch requires an absolute application path and inherited environment",
        ));
    }
    let application_path = dos_path(command.get_program())?;
    let application = wide(&application_path)?;
    if let Some(TpmPipes([request, reply])) = &tpm {
        command
            .arg("-tpmdev")
            .arg(format!(
                "morph,id=lab,request={},reply={}",
                request.0 as usize, reply.0 as usize
            ))
            // No guest physical-presence interface. Its optional 1 KiB RAM
            // window is not page-aligned for WHPX. Keep the full TIS FIFO.
            .args(["-device", "tpm-tis-device,tpmdev=lab,ppi=off"]);
    }
    let mut line = command_line(command, &application_path)?;
    let directory = command
        .get_current_dir()
        .map(|p| dos_path(p.as_os_str()).and_then(|p| wide(&p)))
        .transpose()?;
    let stdin = duplicate_stdio(-10i32 as u32)?;
    let stdout = duplicate_stdio(-11i32 as u32)?;
    let stderr = duplicate_stdio(-12i32 as u32)?;
    let mut handles = vec![stdin.0, stdout.0, stderr.0];
    if let Some(pipes) = &tpm {
        for pipe in &pipes.0 {
            if unsafe { SetHandleInformation(pipe.0, 1, 1) } == 0 {
                return Err(io::Error::last_os_error());
            }
            handles.push(pipe.0);
        }
    }
    let mut jobs = [job];
    let mut attrs = Attributes::new()?;
    attrs.set(HANDLE_LIST, &mut handles)?;
    attrs.set(JOB_LIST, &mut jobs)?;
    let mut startup: StartupInfoEx = unsafe { std::mem::zeroed() };
    startup.startup.cb = std::mem::size_of::<StartupInfoEx>() as u32;
    startup.startup.flags = STARTF_USESTDHANDLES;
    startup.startup.stdin = stdin.0;
    startup.startup.stdout = stdout.0;
    startup.startup.stderr = stderr.0;
    startup.attrs = attrs.ptr();
    // The headless QMP child inherits pipes, not an interactive console.
    let mut flags = EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT;
    if command.get_args().any(|arg| arg == "-qmp") {
        flags |= CREATE_NO_WINDOW;
    }
    let mut info: ProcessInformation = unsafe { std::mem::zeroed() };
    if unsafe {
        CreateProcessW(
            application.as_ptr(),
            line.as_mut_ptr(),
            ptr::null(),
            ptr::null(),
            1,
            flags,
            ptr::null(),
            directory.as_ref().map_or(ptr::null(), |p| p.as_ptr()),
            &mut startup.startup,
            &mut info,
        )
    } == 0
    {
        return Err(io::Error::last_os_error());
    }
    let process = Process(OwnedHandle(info.process));
    let _thread = OwnedHandle(info.thread);
    let mut member = 0;
    if unsafe { IsProcessInJob(info.process, job, &mut member) } == 0 || member == 0 {
        process.terminate();
        let _ = process.wait();
        return Err(io::Error::other(
            "Created process did not verify as a job member",
        ));
    }
    Ok(process)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn tpm_rejects_missing_shared_or_stdio_handles() {
        assert!(TpmPipes::take(0, 1).is_err());
        assert!(TpmPipes::take(4, 4).is_err());
        unsafe {
            assert!(
                TpmPipes::take(
                    GetStdHandle(-10i32 as u32) as usize,
                    GetStdHandle(-11i32 as u32) as usize
                )
                .is_err()
            );
        }
    }
    #[test]
    fn abi_and_quoting() {
        assert_eq!(std::mem::size_of::<StartupInfo>(), 104);
        assert_eq!(std::mem::size_of::<StartupInfoEx>(), 112);
        assert_eq!(std::mem::size_of::<ProcessInformation>(), 24);
        for (arg, expected) in [
            ("", "\"\""),
            ("one two", "\"one two\""),
            ("a\"b", "\"a\\\"b\""),
            ("a\\", "\"a\\\\\""),
            ("abc", "\"abc\""),
        ] {
            let mut result = Vec::new();
            quote(OsStr::new(arg), &mut result).unwrap();
            assert_eq!(String::from_utf16(&result).unwrap(), expected);
        }
        assert!(wide(OsStr::new("a\0b")).is_err());
    }
}
