//! NTFS allocates the raw disk as writes arrive. The guest and QEMU raw
//! filter both see a fixed ceiling. No backing file, resize or disk import.
use super::*;
use std::io::{Seek, SeekFrom};

pub const CAPACITY: u64 = 64 * 1024 * MIB;
const GIB: u64 = 1024 * MIB;

/// Admission is not a reservation. Blank system disks need a realistic Setup
/// budget. Once populated, leave room to resume above the controller's pause
/// threshold. QEMU enforces further growth at write time, not by polling.
pub(super) fn admission(allocated: u64, system: bool) -> u64 {
    let remaining = CAPACITY - allocated;
    match (system, allocated) {
        (false, _) => remaining,
        (true, 0) => 32 * GIB,
        (true, _) => GIB + remaining.min(2 * GIB),
    }
}
const FSCTL_SET_SPARSE: u32 = 0x000900c4;
const FILE_SUPPORTS_SPARSE_FILES: u32 = 0x40;
const IDENTITY: &str = "dynamic.identity";

#[link(name = "kernel32")]
unsafe extern "system" {
    fn DeviceIoControl(
        file: *mut c_void,
        code: u32,
        input: *const c_void,
        input_len: u32,
        output: *mut c_void,
        output_len: u32,
        returned: *mut u32,
        overlapped: *mut c_void,
    ) -> i32;
    fn GetVolumeInformationByHandleW(
        file: *mut c_void,
        volume: *mut u16,
        volume_len: u32,
        serial: *mut u32,
        max_component: *mut u32,
        flags: *mut u32,
        name: *mut u16,
        name_len: u32,
    ) -> i32;
    fn SetEndOfFile(file: *mut c_void) -> i32;
}

fn require_ntfs(file: &fs::File) -> Result<(), String> {
    let mut flags = 0;
    let mut name = [0u16; 32];
    let null = std::ptr::null_mut();
    if unsafe {
        GetVolumeInformationByHandleW(
            file.as_raw_handle().cast(),
            null,
            0,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            &mut flags,
            name.as_mut_ptr(),
            name.len() as u32,
        )
    } == 0
    {
        return Err(io::Error::last_os_error().to_string());
    }
    if flags & FILE_SUPPORTS_SPARSE_FILES == 0 || !name.starts_with(&b"NTFS\0".map(u16::from)) {
        return Err("Dynamic disks require a local NTFS volume with sparse file support".into());
    }
    Ok(())
}

fn initialize(file: &mut fs::File, bytes: u64) -> Result<(), String> {
    check_file(file, true)?;
    require_ntfs(file)?;
    let handle = file.as_raw_handle().cast();
    let mut returned = 0;
    if unsafe {
        DeviceIoControl(
            handle,
            FSCTL_SET_SPARSE,
            std::ptr::null(),
            0,
            std::ptr::null_mut(),
            0,
            &mut returned,
            std::ptr::null_mut(),
        )
    } == 0
    {
        return Err(io::Error::last_os_error().to_string());
    }
    // Set EOF directly: CRT truncate implementations may physically write zeros.
    file.seek(SeekFrom::Start(bytes))
        .map_err(|e| e.to_string())?;
    if unsafe { SetEndOfFile(handle) } == 0 {
        return Err(io::Error::last_os_error().to_string());
    }
    file.rewind().map_err(|e| e.to_string())?;
    Ok(())
}

fn allocation(file: &fs::File, bytes: u64) -> Result<u64, String> {
    check_file(file, false)?;
    let attr = handle_info(file)?.attributes;
    let info = standard_info(file)?;
    if attr & (SPARSE | COMPRESSED | ENCRYPTED) != SPARSE
        || info.end_of_file != bytes as i64
        || !(0..=bytes as i64).contains(&info.allocation_size)
        || info.delete_pending != 0
        || info.directory != 0
        || info.number_of_links != 1
    {
        return Err("Unexpected dynamic disk attributes, allocation or length".into());
    }
    Ok(info.allocation_size as u64)
}

fn identity(file: &fs::File) -> Result<String, String> {
    let info = handle_info(file)?;
    Ok(format!(
        "MORPH-NTFS-1\nbytes={CAPACITY}\nfile={:08x}:{:08x}{:08x}\n",
        info.volume, info.index_high, info.index_low
    ))
}

pub fn create(name: &str, fixture_disk: bool) -> Result<(), String> {
    let fixture_name = name.starts_with("nvme-lab-tpm-dyn-") || name.starts_with("nvme-lab-dyn-");
    if !valid_name(name)
        || (fixture_disk != fixture_name)
        || (!fixture_disk && name.to_ascii_lowercase().starts_with("nvme-lab-"))
    {
        return Err("Invalid or reserved dynamic VM name".into());
    }
    let base = root(true)?;
    let dir = base.join(name);
    // A Windows inventory must not provision a VM that cannot be admitted
    // for Setup. Leave the ordinary storage-only fixture policy unchanged.
    let system = is_system_lab(&dir);
    let reserve = system_reserve(&dir).unwrap_or(RESERVE_BYTES);
    check_space_with_reserve(&base, admission(0, system), reserve)?;
    fs::create_dir(&dir)
        .map_err(|e| format!("Dynamic disk requires an absent VM directory: {e}"))?;
    let _lock = VmLock::acquire(&dir)?;
    let mut file = fs::OpenOptions::new()
        .read(true)
        .write(true)
        .create_new(true)
        .share_mode(0)
        .custom_flags(OPEN_REPARSE_POINT)
        .open(dir.join(DISK_NAME))
        .map_err(|e| e.to_string())?;
    initialize(&mut file, CAPACITY)?;
    if fixture_disk {
        for i in 0..2 {
            let mut chunk = vec![0; MIB as usize];
            fixture::seed_layout(&mut chunk, i, true);
            for block in chunk.chunks_exact(65536) {
                if block.iter().any(|&byte| byte != 0) {
                    file.write_all(block).map_err(|e| e.to_string())?;
                } else {
                    file.seek(SeekFrom::Current(65536))
                        .map_err(|e| e.to_string())?;
                }
            }
        }
    }
    file.sync_all().map_err(|e| e.to_string())?;
    let allocated = allocation(&file, CAPACITY)?;
    if allocated > 2 * MIB {
        return Err("Unexpected initial allocation on sparse disk".into());
    }
    check_space_with_reserve(&dir, admission(allocated, system), reserve)?;
    // The create-only completion record is written last. Never resume an
    // interrupted creation as a blank disk or regenerate a missing identity.
    let record = identity(&file)?;
    let mut metadata = fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .share_mode(0)
        .custom_flags(OPEN_REPARSE_POINT)
        .open(dir.join(IDENTITY))
        .map_err(|e| e.to_string())?;
    check_file(&metadata, true)?;
    metadata
        .write_all(record.as_bytes())
        .and_then(|_| metadata.sync_all())
        .map_err(|e| e.to_string())?;
    println!("Created dynamic NVMe: 64 GiB logical, {allocated} bytes allocated; VM {name}");
    Ok(())
}

pub fn inspect(name: &str) -> Result<(), String> {
    if !valid_name(name) {
        return Err("Invalid VM name".into());
    }
    let dir = managed_dir(&root(false)?.join(name))?;
    let _lock = VmLock::acquire(&dir)?;
    let disk = Disk::open(&dir)?;
    let allocated = allocation(&disk.0, CAPACITY)?;
    println!(
        "Dynamic NVMe: {CAPACITY} logical bytes, {allocated} allocated bytes, {} bytes remaining growth",
        CAPACITY - allocated
    );
    Ok(())
}

/// Keep the same file open without delete sharing throughout the VM run.
pub struct Disk(fs::File);
impl Disk {
    pub fn open(dir: &Path) -> Result<Self, String> {
        let dir = managed_dir(dir)?;
        let file = fs::OpenOptions::new()
            .read(true)
            .share_mode(3)
            .custom_flags(OPEN_REPARSE_POINT)
            .open(dir.join(DISK_NAME))
            .map_err(|e| e.to_string())?;
        require_ntfs(&file)?;
        let path = dir.join(IDENTITY);
        check_existing(&path)?;
        let record = identity(&file)?;
        if fs::metadata(&path).map_err(|e| e.to_string())?.len() != record.len() as u64
            || fs::read(path).map_err(|e| e.to_string())? != record.as_bytes()
        {
            return Err("Missing or mismatched dynamic disk identity".into());
        }
        allocation(&file, CAPACITY)?;
        Ok(Self(file))
    }

    pub fn require_blank(&self) -> Result<(), String> {
        if allocation(&self.0, CAPACITY)? != 0 {
            return Err("System inventory and installation require a blank disk; refusing to reuse a populated image".into());
        }
        Ok(())
    }

    pub fn require_content(&self) -> Result<(), String> {
        if allocation(&self.0, CAPACITY)? == 0 {
            return Err("Disk-only boot requires a populated system disk".into());
        }
        Ok(())
    }

    pub fn admit(&self, dir: &Path) -> Result<(), String> {
        let allocated = allocation(&self.0, CAPACITY)?;
        let reserve = system_reserve(dir);
        check_space_with_reserve(
            dir,
            admission(allocated, reserve.is_some()),
            reserve.unwrap_or(RESERVE_BYTES),
        )
    }

    pub fn check_running(&self, dir: &Path) -> Result<(), String> {
        let allocated = allocation(&self.0, CAPACITY)?;
        match system_reserve(dir) {
            // This is the last-resort job watchdog, not the growth policy.
            Some(reserve) => check_space_with_reserve(dir, 0, reserve),
            None => check_space(dir, CAPACITY - allocated),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Read;

    #[test]
    fn sparse_growth_holes_and_reopen() {
        let bytes = 16 * MIB;
        let path = env::temp_dir().join(format!(
            "morph-sparse-{}-{}.raw",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let mut f = fs::OpenOptions::new()
            .create_new(true)
            .read(true)
            .write(true)
            .open(&path)
            .unwrap();
        assert!(allocation(&f, 0).is_err());
        initialize(&mut f, bytes).unwrap();
        assert_eq!(allocation(&f, bytes).unwrap(), 0);
        assert!(check_file(&f, true).is_err());
        assert!(allocation(&f, CAPACITY).is_err());
        let id = identity(&f).unwrap();
        f.seek(SeekFrom::Start(bytes - 4096)).unwrap();
        f.write_all(&[0x5a; 4096]).unwrap();
        f.sync_all().unwrap();
        drop(f);
        let mut f = fs::File::open(&path).unwrap();
        assert_eq!(identity(&f).unwrap(), id);
        assert!((4096..bytes).contains(&allocation(&f, bytes).unwrap()));
        let mut buf = [1; 4096];
        f.read_exact(&mut buf).unwrap();
        assert_eq!(buf, [0; 4096]);
        f.seek(SeekFrom::Start(bytes - 4096)).unwrap();
        f.read_exact(&mut buf).unwrap();
        assert_eq!(buf, [0x5a; 4096]);
        drop(f);
        fs::remove_file(path).unwrap();
    }
}
