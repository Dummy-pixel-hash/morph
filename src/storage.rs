//! Local raw NVMe disks: fully allocated by default, opt-in sparse NTFS.
//! This is not protection against a malicious process running as the same user.
use std::{
    env,
    ffi::c_void,
    fs,
    io::{self, Write},
    os::windows::{
        ffi::OsStrExt,
        fs::{MetadataExt, OpenOptionsExt},
        io::AsRawHandle,
    },
    path::{Path, PathBuf},
};

pub mod dynamic;
pub mod usage;

const MIB: u64 = 1024 * 1024;
const MAX_DISK_MIB: u64 = 128 * 1024;
const RESERVE_BYTES: u64 = 8 * 1024 * MIB;
pub const SYSTEM_RESERVE_BYTES: u64 = 20 * 1024 * MIB;
const DISK_NAME: &str = "disk.raw";
const REPARSE: u32 = 0x400;
const SPARSE: u32 = 0x200;
const COMPRESSED: u32 = 0x800;
const ENCRYPTED: u32 = 0x4000;
const OPEN_REPARSE_POINT: u32 = 0x00200000;

#[repr(C)]
struct FileInfo {
    attributes: u32,
    creation: [u32; 2],
    access: [u32; 2],
    write: [u32; 2],
    volume: u32,
    size_high: u32,
    size_low: u32,
    links: u32,
    index_high: u32,
    index_low: u32,
}

// Windows SDK FILE_STANDARD_INFO (FileStandardInfo = 1).
#[repr(C)]
struct FileStandardInfo {
    allocation_size: i64,
    end_of_file: i64,
    number_of_links: u32,
    delete_pending: u8,
    directory: u8,
}

#[link(name = "kernel32")]
unsafe extern "system" {
    fn GetFileInformationByHandleEx(
        file: *mut c_void,
        class: u32,
        info: *mut c_void,
        size: u32,
    ) -> i32;
    fn GetFileInformationByHandle(file: *mut c_void, info: *mut FileInfo) -> i32;
    fn GetDiskFreeSpaceExW(
        path: *const u16,
        available: *mut u64,
        total: *mut u64,
        free: *mut u64,
    ) -> i32;
    fn GetDriveTypeW(root: *const u16) -> u32;
}

fn size_bytes(mib: u64) -> Result<u64, String> {
    if !(256..=MAX_DISK_MIB).contains(&mib) || mib % 256 != 0 {
        return Err(format!(
            "Private disk must be 256–{MAX_DISK_MIB} MiB in 256 MiB increments"
        ));
    }
    Ok(mib * MIB)
}

fn checked_dir(path: &Path) -> Result<(), String> {
    let md = fs::symlink_metadata(path).map_err(|e| format!("{}: {e}", path.display()))?;
    if !md.is_dir() || md.file_attributes() & REPARSE != 0 {
        return Err(format!("Not a plain directory: {}", path.display()));
    }
    Ok(())
}

fn checked_ancestors(path: &Path) -> Result<(), String> {
    for p in path.ancestors().filter(|p| !p.as_os_str().is_empty()) {
        checked_dir(p)?;
    }
    Ok(())
}

fn valid_name(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= 48
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
        && !matches!(
            name.to_ascii_uppercase().as_str(),
            "CON"
                | "PRN"
                | "AUX"
                | "NUL"
                | "COM1"
                | "COM2"
                | "COM3"
                | "COM4"
                | "COM5"
                | "COM6"
                | "COM7"
                | "COM8"
                | "COM9"
                | "LPT1"
                | "LPT2"
                | "LPT3"
                | "LPT4"
                | "LPT5"
                | "LPT6"
                | "LPT7"
                | "LPT8"
                | "LPT9"
        )
}

fn mkdir_plain(path: &Path) -> Result<(), String> {
    match fs::create_dir(path) {
        Ok(()) => (),
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => (),
        Err(e) => return Err(e.to_string()),
    }
    checked_dir(path)
}

fn runtime_location() -> Result<PathBuf, String> {
    let local = PathBuf::from(env::var_os("LOCALAPPDATA").ok_or("LOCALAPPDATA unavailable")?);
    // Require a local fixed drive, not a UNC path or device namespace.
    let prefix = local.components().next().ok_or("Invalid LOCALAPPDATA")?;
    let drive = match prefix {
        std::path::Component::Prefix(p) => match p.kind() {
            std::path::Prefix::Disk(d) => d,
            _ => return Err("LOCALAPPDATA must be on a local fixed drive".into()),
        },
        _ => return Err("LOCALAPPDATA must be absolute".into()),
    };
    if !local.is_absolute() || unsafe { GetDriveTypeW([drive as u16, 58, 92, 0].as_ptr()) } != 3 {
        return Err("LOCALAPPDATA must be on a local fixed drive".into());
    }
    Ok(local.join("MORPH"))
}

fn runtime_path() -> Result<PathBuf, String> {
    let base = runtime_location()?;
    checked_ancestors(base.parent().ok_or("Missing runtime parent")?)?;
    Ok(base)
}

fn root(create: bool) -> Result<PathBuf, String> {
    let base = runtime_path()?;
    let vms = base.join("vms");
    if create {
        mkdir_plain(&base)?;
        mkdir_plain(&vms)?;
    } else {
        checked_dir(&base)?;
        checked_dir(&vms)?;
    }
    fs::canonicalize(vms).map_err(|e| e.to_string())
}

fn handle_info(file: &fs::File) -> Result<FileInfo, String> {
    let mut info: FileInfo = unsafe { std::mem::zeroed() };
    if unsafe { GetFileInformationByHandle(file.as_raw_handle().cast(), &mut info) } == 0 {
        return Err(io::Error::last_os_error().to_string());
    }
    Ok(info)
}

fn check_file(file: &fs::File, reject_allocation_flags: bool) -> Result<(), String> {
    let info = handle_info(file)?;
    let forbidden = REPARSE
        | if reject_allocation_flags {
            SPARSE | COMPRESSED | ENCRYPTED
        } else {
            0
        };
    if !file.metadata().map_err(|e| e.to_string())?.is_file()
        || info.attributes & forbidden != 0
        || info.links != 1
    {
        return Err("Expected a regular, single-link file with permitted attributes".into());
    }
    Ok(())
}

fn standard_info(file: &fs::File) -> Result<FileStandardInfo, String> {
    let mut info: FileStandardInfo = unsafe { std::mem::zeroed() };
    if unsafe {
        GetFileInformationByHandleEx(
            file.as_raw_handle().cast(),
            1,
            (&mut info as *mut FileStandardInfo).cast(),
            std::mem::size_of::<FileStandardInfo>() as u32,
        )
    } == 0
    {
        return Err(io::Error::last_os_error().to_string());
    }
    Ok(info)
}

fn check_full_allocation(file: &fs::File, expected: u64) -> Result<(), String> {
    let info = standard_info(file)?;
    if info.end_of_file != expected as i64
        || info.allocation_size < info.end_of_file
        || info.number_of_links != 1
        || info.delete_pending != 0
        || info.directory != 0
    {
        return Err("Private disk is not fully allocated or has unexpected file state".into());
    }
    Ok(())
}

pub fn check_existing(path: &Path) -> Result<(), String> {
    let file = fs::OpenOptions::new()
        .read(true)
        .custom_flags(OPEN_REPARSE_POINT)
        .open(path)
        .map_err(|e| format!("{}: {e}", path.display()))?;
    check_file(&file, false)
}

pub fn check_optional(path: &Path) -> Result<(), String> {
    match fs::symlink_metadata(path) {
        Ok(_) => check_existing(path),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(()),
        Err(e) => Err(e.to_string()),
    }
}

// Exclusive handle is released automatically on process exit; no stale lock deletion.
pub struct VmLock {
    _file: fs::File,
}
impl VmLock {
    pub fn acquire(dir: &Path) -> Result<Self, String> {
        checked_dir(dir)?;
        let file = fs::OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .share_mode(0)
            .custom_flags(OPEN_REPARSE_POINT)
            .open(dir.join(".morph.lock"))
            .map_err(|e| format!("VM lock unavailable: {e}"))?;
        check_file(&file, false)?;
        Ok(Self { _file: file })
    }
}

pub fn check_space(dir: &Path, requested: u64) -> Result<(), String> {
    check_space_with_reserve(dir, requested, RESERVE_BYTES)
}

pub fn system_reserve(dir: &Path) -> Option<u64> {
    is_system_lab(dir).then_some(SYSTEM_RESERVE_BYTES)
}

fn available_bytes(dir: &Path) -> Result<u64, String> {
    let wide: Vec<u16> = dir.as_os_str().encode_wide().chain(Some(0)).collect();
    let mut available = 0u64;
    if unsafe {
        GetDiskFreeSpaceExW(
            wide.as_ptr(),
            &mut available,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
        )
    } == 0
    {
        return Err(io::Error::last_os_error().to_string());
    }
    Ok(available)
}

fn check_space_with_reserve(dir: &Path, requested: u64, reserve: u64) -> Result<(), String> {
    check_available_space(available_bytes(dir)?, requested, reserve)
}

fn check_available_space(available: u64, requested: u64, reserve: u64) -> Result<(), String> {
    let required = requested.saturating_add(reserve);
    if available < required {
        return Err(format!(
            "Insufficient storage: {} MiB free; {} MiB required including {} GiB reserve",
            available / MIB,
            required / MIB,
            reserve / (1024 * MIB)
        ));
    }
    Ok(())
}

pub fn managed_dir(path: &Path) -> Result<PathBuf, String> {
    let root = root(false)?;
    checked_dir(path)?;
    let dir = fs::canonicalize(path).map_err(|e| e.to_string())?;
    if dir.parent() != Some(root.as_path())
        || !dir
            .file_name()
            .and_then(|n| n.to_str())
            .is_some_and(valid_name)
    {
        return Err("Private disk requires a direct child of LOCALAPPDATA\\MORPH\\vms".into());
    }
    Ok(dir)
}

pub fn private_disk(dir: &Path) -> Result<PathBuf, String> {
    let dir = managed_dir(dir)?;
    check_space(&dir, 0)?;
    let path = dir.join(DISK_NAME);
    let file = fs::OpenOptions::new()
        .read(true)
        .custom_flags(OPEN_REPARSE_POINT)
        .open(&path)
        .map_err(|e| format!("Private disk: {e}"))?;
    check_file(&file, true)?;
    let len = file.metadata().map_err(|e| e.to_string())?.len();
    if len % MIB != 0 || size_bytes(len / MIB)? != len {
        return Err("Invalid private raw disk size".into());
    }
    check_full_allocation(&file, len)?;
    Ok(path)
}

/// Bind a disposable TPM lab to the same host files across cold boots. Check
/// under VmLock; file IDs detect replacement, not rollback or in-place edits.
pub struct TpmBinding<'a> {
    pub fresh: bool,
    pub dynamic: bool,
    pub id: &'a str,
    pub worker: &'a str,
}

impl TpmBinding<'_> {
    pub fn validate(&self) -> Result<(), String> {
        if self.id.len() != 32
            || self.id.as_bytes()[12] != b'4'
            || !matches!(self.id.as_bytes()[16], b'8' | b'9' | b'a' | b'b')
            || !self
                .id
                .bytes()
                .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
            || !crate::artifacts::valid_digest(self.worker)
            || self.worker.bytes().any(|b| b.is_ascii_uppercase())
        {
            return Err("Invalid TPM lab identity".into());
        }
        Ok(())
    }

    pub fn bind(&self, dir: &Path, manifest: &str, vars: &Path) -> Result<(), String> {
        self.validate()?;
        if !crate::artifacts::valid_digest(manifest)
            || manifest.bytes().any(|b| b.is_ascii_uppercase())
        {
            return Err("Expected lowercase TPM lab manifest digest".into());
        }
        let file_id = |path: &Path| -> Result<String, String> {
            let file = fs::OpenOptions::new()
                .read(true)
                .custom_flags(OPEN_REPARSE_POINT)
                .open(path)
                .map_err(|e| e.to_string())?;
            // The sparse disk has already passed dynamic::Disk::open under
            // VmLock; retain strict allocation checks on the flash itself.
            check_file(&file, !(self.dynamic && path == dir.join(DISK_NAME)))?;
            let info = handle_info(&file)?;
            Ok(format!(
                "{:08x}:{:08x}{:08x}:{}",
                info.volume,
                info.index_high,
                info.index_low,
                file.metadata().map_err(|e| e.to_string())?.len()
            ))
        };
        let expected = format!(
            "MORPH-TPM-1\nid={}\nworker={}\nmanifest={}\ndisk={}\nflash={}\n",
            self.id,
            self.worker,
            manifest,
            file_id(&dir.join(DISK_NAME))?,
            file_id(vars)?
        );
        let path = dir.join("tpm.identity");
        if self.fresh {
            let mut file = fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .share_mode(0)
                .custom_flags(OPEN_REPARSE_POINT)
                .open(path)
                .map_err(|e| e.to_string())?;
            file.write_all(expected.as_bytes())
                .and_then(|_| file.sync_all())
                .map_err(|e| e.to_string())
        } else {
            check_existing(&path)?;
            if fs::metadata(&path).map_err(|e| e.to_string())?.len() != expected.len() as u64
                || fs::read(path).map_err(|e| e.to_string())? != expected.as_bytes()
            {
                return Err("TPM, disk, flash or package identity mismatch".into());
            }
            Ok(())
        }
    }
}

pub fn is_system_lab(dir: &Path) -> bool {
    dir.file_name()
        .and_then(|s| s.to_str())
        .is_some_and(|name| name.to_ascii_lowercase().starts_with("win11-lab-"))
}

/// A combined lab must never silently launch without its original devices.
pub fn check_tpm_profile(dir: &Path, binding: Option<&TpmBinding<'_>>) -> Result<(), String> {
    let name = dir
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or_default()
        .to_ascii_lowercase();
    let system = is_system_lab(dir);
    let reserved = system || name.starts_with("nvme-lab-tpm-");
    let identity = dir.join("tpm.identity");
    let Some(binding) = binding else {
        if reserved || identity.try_exists().map_err(|e| e.to_string())? {
            return Err("Combined TPM lab requires its bound private devices".into());
        }
        return Ok(());
    };
    binding.validate()?;
    let dynamic_name = system || name.starts_with("nvme-lab-tpm-dyn-");
    let expected = if binding.dynamic {
        dynamic::CAPACITY
    } else {
        256 * MIB
    };
    if !reserved
        || dynamic_name != binding.dynamic
        || fs::metadata(dir.join(DISK_NAME))
            .map_err(|e| e.to_string())?
            .len()
            != expected
    {
        return Err("TPM fixture name or disk capacity does not match storage mode".into());
    }
    for path in [
        identity,
        dir.join("experimental-vars.fd"),
        dir.join("experimental-vars.identity"),
    ] {
        if binding.fresh {
            match fs::symlink_metadata(path) {
                Err(e) if e.kind() == io::ErrorKind::NotFound => (),
                _ => return Err("Refusing to provision TPM over existing VM state".into()),
            }
        } else {
            check_existing(&path)?;
        }
    }
    Ok(())
}

/// Bind new experimental NVRAM to its verified code and template hashes.
/// This detects accidental mixing, not malicious same-user changes.
/// The caller holds the exclusive VM lock.
pub fn bind_experimental_flash(
    dir: &Path,
    vars: &Path,
    code: &str,
    template: &str,
) -> Result<(), String> {
    if !crate::artifacts::valid_digest(code) || !crate::artifacts::valid_digest(template) {
        return Err("Invalid firmware identity digest".into());
    }
    let identity = dir.join("experimental-vars.identity");
    let expected = format!(
        "MORPH-PFLASH-1\ncode={}\ntemplate={}\n",
        code.to_ascii_lowercase(),
        template.to_ascii_lowercase()
    );
    match fs::symlink_metadata(&identity) {
        Ok(_) => {
            check_existing(&identity)?;
            if fs::metadata(&identity).map_err(|e| e.to_string())?.len() != expected.len() as u64
                || fs::read(&identity).map_err(|e| e.to_string())? != expected.as_bytes()
            {
                return Err("Experimental variable flash belongs to a different firmware pair; use a separate VM directory".into());
            }
            Ok(())
        }
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            match fs::symlink_metadata(vars) {
                Ok(_) => return Err("Existing experimental variables have no firmware identity; preserved unchanged. Use a new managed VM directory.".into()),
                Err(e) if e.kind() == io::ErrorKind::NotFound => (),
                Err(e) => return Err(e.to_string()),
            }
            let mut file = fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .share_mode(0)
                .custom_flags(OPEN_REPARSE_POINT)
                .open(&identity)
                .map_err(|e| e.to_string())?;
            let result = (|| {
                check_file(&file, false)?;
                file.write_all(expected.as_bytes())
                    .map_err(|e| e.to_string())?;
                file.sync_all().map_err(|e| e.to_string())
            })();
            drop(file);
            if result.is_err() {
                let _ = fs::remove_file(&identity);
            }
            result
        }
        Err(e) => Err(e.to_string()),
    }
}

/// Copy a clean flash template once, preserving existing guest variables on later boots.
/// The caller holds the exclusive VM lock for the entire operation.
pub fn initialize_flash(dir: &Path, destination: &Path, template: &Path) -> Result<(), String> {
    const FLASH_SIZE: u64 = 64 * MIB;
    check_existing(template)?;
    let mut source = fs::File::open(template).map_err(|e| e.to_string())?;
    if source.metadata().map_err(|e| e.to_string())?.len() != FLASH_SIZE {
        return Err("ARM64 flash template must be exactly 64 MiB".into());
    }
    match fs::symlink_metadata(destination) {
        Ok(_) => {
            check_existing(destination)?;
            let existing = fs::OpenOptions::new()
                .read(true)
                .write(true)
                .custom_flags(OPEN_REPARSE_POINT)
                .open(destination)
                .map_err(|e| e.to_string())?;
            check_file(&existing, true)?;
            if existing.metadata().map_err(|e| e.to_string())?.len() != FLASH_SIZE {
                return Err(
                    "Existing VM variable flash has invalid size; refusing to overwrite".into(),
                );
            }
            return Ok(());
        }
        Err(e) if e.kind() == io::ErrorKind::NotFound => (),
        Err(e) => return Err(e.to_string()),
    }
    check_space(dir, FLASH_SIZE)?;
    let mut dest = fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .share_mode(0)
        .custom_flags(OPEN_REPARSE_POINT)
        .open(destination)
        .map_err(|e| e.to_string())?;
    let result = (|| {
        check_file(&dest, true)?;
        if io::copy(&mut source, &mut dest).map_err(|e| e.to_string())? != FLASH_SIZE {
            return Err("Incomplete variable flash copy".into());
        }
        dest.sync_all().map_err(|e| e.to_string())?;
        check_file(&dest, true)
    })();
    drop(dest);
    if result.is_err() {
        let _ = fs::remove_file(destination);
    }
    result
}

mod fixture;

pub fn create(name: &str, mib: u64) -> Result<(), String> {
    create_raw(name, mib, false)
}

/// Lab only: the fixture must never target an existing VM or user disk.
pub fn create_fixture(name: &str) -> Result<(), String> {
    if !name.starts_with("nvme-lab-") {
        return Err("Fixture requires a new nvme-lab- VM name".into());
    }
    create_raw(name, 256, true)
}

fn create_raw(name: &str, mib: u64, fixture: bool) -> Result<(), String> {
    let bytes = size_bytes(mib)?;
    if is_system_lab(Path::new(name))
        || name.to_ascii_lowercase().starts_with("nvme-lab-tpm-dyn-")
        || name.to_ascii_lowercase().starts_with("nvme-lab-dyn-")
    {
        return Err("Dynamic lab disks require --dynamic".into());
    }
    if !valid_name(name) {
        return Err(
            "Invalid VM name; use 1–48 ASCII letters, digits, hyphens or underscores".into(),
        );
    }
    let root = root(true)?;
    check_space(&root, bytes)?;
    let dir = root.join(name);
    if fixture {
        fs::create_dir(&dir).map_err(|e| format!("Fixture requires a new VM directory: {e}"))?;
    } else {
        mkdir_plain(&dir)?;
    }
    let _lock = VmLock::acquire(&dir)?;
    let path = dir.join(DISK_NAME);
    let mut file = fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .share_mode(0)
        .custom_flags(OPEN_REPARSE_POINT)
        .open(&path)
        .map_err(|e| format!("Create private disk (never overwrite): {e}"))?;
    let result = (|| {
        check_file(&file, true)?;
        // Explicit allocation, not a sparse file or a backing chain. No host data copied.
        let mut chunk = vec![0u8; MIB as usize];
        for i in 0..mib {
            if i % 64 == 0 {
                check_space(&dir, (mib - i) * MIB)?;
            }
            if fixture && i < 2 {
                fixture::seed(&mut chunk, i);
            }
            file.write_all(&chunk).map_err(|e| e.to_string())?;
            if fixture && i < 2 {
                chunk.fill(0);
            }
        }
        file.sync_all().map_err(|e| e.to_string())?;
        check_file(&file, true)?;
        check_full_allocation(&file, bytes)?;
        check_space(&dir, 0)
    })();
    drop(file);
    if let Err(e) = result {
        let _ = fs::remove_file(&path);
        return Err(e);
    }
    println!("Created {mib} MiB private raw disk: {}", path.display());
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn system_admission_and_emergency_floor_are_separate() {
        let gib = 1024 * MIB;
        assert_eq!(RESERVE_BYTES, 8 * gib);
        assert_eq!(SYSTEM_RESERVE_BYTES, 20 * gib);
        assert_eq!(system_reserve(Path::new("WIN11-LAB-new")), Some(20 * gib));
        assert_eq!(system_reserve(Path::new("nvme-lab-tpm-dyn-01")), None);
        for (allocated, threshold) in [(0, 52), (3, 23), (63, 22), (64, 21)] {
            let requested = dynamic::admission(allocated * gib, true);
            assert!(
                check_available_space(threshold * gib, requested, SYSTEM_RESERVE_BYTES).is_ok()
            );
            assert!(
                check_available_space(threshold * gib - 1, requested, SYSTEM_RESERVE_BYTES)
                    .is_err()
            );
            assert_eq!(
                dynamic::admission(allocated * gib, false),
                (64 - allocated) * gib
            );
        }
        assert!(check_available_space(84380 * MIB, 0, SYSTEM_RESERVE_BYTES).is_ok());
        assert!(check_available_space(20 * gib - 1, 0, SYSTEM_RESERVE_BYTES).is_err());
    }
    #[test]
    fn names_and_sizes() {
        for n in ["", "..", "a/b", "a\\b", "CON", "lpt9", "C:", "a.", "a b"] {
            assert!(!valid_name(n), "{n}");
        }
        assert!(valid_name("win-arm64_1"));
        for n in [0, 255, 257, 32769, MAX_DISK_MIB + 256, u64::MAX] {
            assert!(size_bytes(n).is_err());
        }
        assert_eq!(size_bytes(256).unwrap(), 256 * MIB);
        assert_eq!(size_bytes(65536).unwrap(), 65536 * MIB);
        assert_eq!(size_bytes(MAX_DISK_MIB).unwrap(), MAX_DISK_MIB * MIB);
        assert_eq!(std::mem::size_of::<FileStandardInfo>(), 24);
    }
    #[test]
    fn reserved_dynamic_profiles_never_fall_back_to_fixed_disks() {
        for name in [
            "win11-lab-test",
            "WIN11-LAB-test",
            "nvme-lab-tpm-dyn-test",
            "nvme-lab-dyn-test",
        ] {
            assert_eq!(
                create_raw(name, 256, false).unwrap_err(),
                "Dynamic lab disks require --dynamic"
            );
        }
        assert!(check_tpm_profile(Path::new("Win11-Lab-test"), None).is_err());
    }

    #[test]
    fn tpm_fixture_requires_the_same_devices_and_worker() {
        let dir = env::temp_dir().join(format!(
            "nvme-lab-tpm-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&dir).unwrap();
        let lock = VmLock::acquire(&dir).unwrap();
        let disk = dir.join(DISK_NAME);
        let vars = dir.join("experimental-vars.fd");
        let create_disk = || fs::File::create(&disk).unwrap().set_len(256 * MIB).unwrap();
        create_disk();
        let mut binding = TpmBinding {
            fresh: true,
            dynamic: false,
            id: "aaaaaaaaaaaa4aaaaaaaaaaaaaaaaaaa",
            worker: &"b".repeat(64),
        };
        let manifest = "c".repeat(64);
        assert!(check_tpm_profile(&dir, None).is_err());
        check_tpm_profile(&dir, Some(&binding)).unwrap();
        fs::write(&vars, b"flash").unwrap();
        fs::write(dir.join("experimental-vars.identity"), b"identity").unwrap();
        binding.bind(&dir, &manifest, &vars).unwrap();
        assert!(check_tpm_profile(&dir, Some(&binding)).is_err());
        binding.fresh = false;
        check_tpm_profile(&dir, Some(&binding)).unwrap();
        binding.bind(&dir, &manifest, &vars).unwrap();
        assert!(binding.bind(&dir, &"d".repeat(64), &vars).is_err());
        assert!(
            TpmBinding {
                worker: &"e".repeat(64),
                ..binding
            }
            .bind(&dir, &manifest, &vars)
            .is_err()
        );
        assert!(
            TpmBinding {
                id: "ffffffffffff4fff8fffffffffffffff",
                ..binding
            }
            .bind(&dir, &manifest, &vars)
            .is_err()
        );
        let saved_vars = dir.join("original.fd");
        fs::rename(&vars, &saved_vars).unwrap();
        fs::write(&vars, b"flash").unwrap();
        assert!(binding.bind(&dir, &manifest, &vars).is_err());
        fs::remove_file(&vars).unwrap();
        fs::rename(&saved_vars, &vars).unwrap();
        fs::rename(&disk, dir.join("original.raw")).unwrap();
        create_disk();
        assert!(binding.bind(&dir, &manifest, &vars).is_err());
        fs::remove_file(&vars).unwrap();
        assert!(check_tpm_profile(&dir, Some(&binding)).is_err());
        drop(lock);
        fs::remove_dir_all(dir).unwrap();
    }
    #[test]
    fn full_allocation_checks_expected_length() {
        let dir = env::temp_dir().join(format!(
            "morph-allocation-test-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&dir).unwrap();
        let path = dir.join("allocation.raw");
        let mut file = fs::OpenOptions::new()
            .read(true)
            .write(true)
            .create_new(true)
            .open(&path)
            .unwrap();
        file.write_all(&vec![0u8; MIB as usize]).unwrap();
        file.sync_all().unwrap();
        assert!(check_full_allocation(&file, MIB).is_ok());
        assert!(check_full_allocation(&file, 2 * MIB).is_err());
        drop(file);
        fs::remove_file(path).unwrap();
        fs::remove_dir(dir).unwrap();
    }
    #[test]
    fn experimental_flash_identity_prevents_cross_firmware_reuse() {
        let dir = env::temp_dir().join(format!(
            "morph-flash-identity-test-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&dir).unwrap();
        let lock = VmLock::acquire(&dir).unwrap();
        let vars = dir.join("experimental-vars.fd");
        let code = "a".repeat(64);
        let template = "b".repeat(64);
        fs::write(&vars, b"legacy state").unwrap();
        assert!(bind_experimental_flash(&dir, &vars, &code, &template).is_err());
        assert_eq!(fs::read(&vars).unwrap(), b"legacy state");
        fs::remove_file(&vars).unwrap();
        bind_experimental_flash(&dir, &vars, &code, &template).unwrap();
        fs::write(&vars, b"new state").unwrap();
        bind_experimental_flash(&dir, &vars, &code.to_uppercase(), &template).unwrap();
        assert!(bind_experimental_flash(&dir, &vars, &"c".repeat(64), &template).is_err());
        assert!(bind_experimental_flash(&dir, &vars, &code, &"c".repeat(64)).is_err());
        assert_eq!(fs::read(&vars).unwrap(), b"new state");
        drop(lock);
        fs::remove_dir_all(dir).unwrap();
    }
    #[test]
    fn flash_initialization_preserves_existing_state() {
        use std::io::{Seek, SeekFrom};
        let dir = env::temp_dir().join(format!(
            "morph-flash-test-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&dir).unwrap();
        let lock = VmLock::acquire(&dir).unwrap();
        let template = dir.join("template.fd");
        let destination = dir.join("vars.fd");
        let mut source = fs::File::create(&template).unwrap();
        source.write_all(b"template").unwrap();
        source.set_len(64 * MIB).unwrap();
        drop(source);
        initialize_flash(&dir, &destination, &template).unwrap();
        assert_eq!(fs::metadata(&destination).unwrap().len(), 64 * MIB);
        let mut existing = fs::OpenOptions::new()
            .write(true)
            .open(&destination)
            .unwrap();
        existing.seek(SeekFrom::Start(0)).unwrap();
        existing.write_all(b"modified").unwrap();
        drop(existing);
        initialize_flash(&dir, &destination, &template).unwrap();
        let mut existing = fs::File::open(&destination).unwrap();
        let mut prefix = [0; 8];
        std::io::Read::read_exact(&mut existing, &mut prefix).unwrap();
        assert_eq!(&prefix, b"modified");
        drop(existing);
        fs::OpenOptions::new()
            .write(true)
            .open(&destination)
            .unwrap()
            .set_len(128)
            .unwrap();
        assert!(initialize_flash(&dir, &destination, &template).is_err());
        assert_eq!(fs::metadata(&destination).unwrap().len(), 128);
        drop(lock);
        fs::remove_dir_all(dir).unwrap();
    }
    #[test]
    fn exclusive_lock_and_hard_link_rejection() {
        let dir = env::temp_dir().join(format!(
            "morph-storage-test-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&dir).unwrap();
        let lock = VmLock::acquire(&dir).unwrap();
        assert!(VmLock::acquire(&dir).is_err());
        drop(lock);
        drop(VmLock::acquire(&dir).unwrap());
        let file = dir.join("one");
        let link = dir.join("two");
        fs::write(&file, b"test").unwrap();
        assert!(check_existing(&file).is_ok());
        fs::hard_link(&file, &link).unwrap();
        assert!(check_existing(&file).is_err());
        fs::remove_file(link).unwrap();
        fs::remove_file(file).unwrap();
        fs::remove_file(dir.join(".morph.lock")).unwrap();
        fs::remove_dir(dir).unwrap();
    }
}
