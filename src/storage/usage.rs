//! Read-only host allocation inventory. No VM locks, content reads or cleanup.
use super::*;
use std::collections::HashSet;

const GIB: u64 = 1024 * MIB;
const FILE_READ_ATTRIBUTES: u32 = 0x80;
const FILE_LIST_DIRECTORY: u32 = 1;
const FILE_FLAG_BACKUP_SEMANTICS: u32 = 0x02000000;
const FILE_ATTRIBUTE_DIRECTORY: u32 = 0x10;
const SHARE_READ_WRITE: u32 = 3;

#[derive(Debug, PartialEq, Eq)]
pub enum ManagedDisk {
    Missing,
    Unavailable,
    Measured {
        allocated: u64,
        capacity: u64,
        sparse: bool,
    },
}

impl ManagedDisk {
    /// Storage target for a system lab, based only on the measured disk shape.
    /// Does not validate the disk identity, contents or launch profile.
    pub fn system_required_free_bytes(&self) -> Option<u64> {
        match *self {
            Self::Measured {
                allocated,
                capacity: dynamic::CAPACITY,
                sparse: true,
            } if allocated <= dynamic::CAPACITY => {
                Some(SYSTEM_RESERVE_BYTES + dynamic::admission(allocated, true))
            }
            _ => None,
        }
    }
}

pub struct ManagedVm {
    pub name: String,
    pub disk: ManagedDisk,
}

#[derive(Default)]
pub struct ManagedInventory {
    pub vms: Vec<ManagedVm>,
    pub skipped: usize,
    pub volume_free_bytes: Option<u64>,
}

pub fn managed_inventory() -> Result<ManagedInventory, String> {
    managed_inventory_at(&runtime_location()?)
}

fn managed_inventory_at(base: &Path) -> Result<ManagedInventory, String> {
    if base
        .components()
        .any(|part| part == std::path::Component::ParentDir)
    {
        return Err("Invalid managed storage path".into());
    }
    let vms = base.join("vms");
    let ancestors: Vec<_> = vms.ancestors().collect();
    // Open from the drive root down. Keep plain directory handles open without
    // delete sharing while using their child paths, so renames can't swap them.
    let mut parents = Vec::new();
    let mut deepest = None;
    for path in ancestors.into_iter().rev() {
        match plain_directory(path) {
            Ok(dir) => {
                parents.push(dir);
                deepest = Some(path);
            }
            Err(e) if e.kind() == io::ErrorKind::NotFound && (path == base || path == vms) => break,
            Err(e) => return Err(format!("Cannot open managed VM storage: {e}")),
        }
    }
    // Query only a verified directory, while its ancestor handles are held.
    // If storage hasn't been created yet, its existing parent is on the same volume.
    let mut inventory = ManagedInventory {
        volume_free_bytes: deepest.and_then(|path| available_bytes(path).ok()),
        ..Default::default()
    };
    if deepest != Some(vms.as_path()) {
        return Ok(inventory);
    }
    for entry in fs::read_dir(vms).map_err(|e| format!("Cannot list managed VMs: {e}"))? {
        let Ok(entry) = entry else {
            inventory.skipped += 1;
            continue;
        };
        let Ok(name) = entry.file_name().into_string() else {
            continue;
        };
        if !valid_name(&name) {
            continue;
        }
        match entry.metadata() {
            Ok(md) if md.file_attributes() & REPARSE != 0 => {
                inventory.skipped += 1;
                continue;
            }
            Ok(md) if !md.is_dir() => continue,
            Err(_) => {
                inventory.skipped += 1;
                continue;
            }
            _ => {}
        }
        let path = entry.path();
        let Ok(_dir) = plain_directory(&path) else {
            inventory.skipped += 1;
            continue;
        };
        inventory.vms.push(ManagedVm {
            name,
            disk: managed_disk(&path.join(DISK_NAME)),
        });
    }
    inventory
        .vms
        .sort_by_cached_key(|vm| vm.name.to_ascii_lowercase());
    Ok(inventory)
}

fn plain_directory(path: &Path) -> io::Result<fs::File> {
    let file = fs::OpenOptions::new()
        .access_mode(FILE_READ_ATTRIBUTES | FILE_LIST_DIRECTORY)
        .share_mode(SHARE_READ_WRITE)
        .custom_flags(OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS)
        .open(path)?;
    let md = file.metadata()?;
    if md.file_attributes() & (REPARSE | FILE_ATTRIBUTE_DIRECTORY) != FILE_ATTRIBUTE_DIRECTORY {
        return Err(io::Error::other("expected a plain directory"));
    }
    Ok(file)
}

fn managed_disk(path: &Path) -> ManagedDisk {
    let file = match open_attributes(path) {
        Ok(file) => file,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return ManagedDisk::Missing,
        Err(_) => return ManagedDisk::Unavailable,
    };
    let (Ok(info), Ok(size)) = (handle_info(&file), standard_info(&file)) else {
        return ManagedDisk::Unavailable;
    };
    if info.attributes & REPARSE != 0
        || info.links != 1
        || size.directory != 0
        || size.delete_pending != 0
    {
        return ManagedDisk::Unavailable;
    }
    let (Ok(allocated), Ok(capacity)) = (allocated_bytes(&size), u64::try_from(size.end_of_file))
    else {
        return ManagedDisk::Unavailable;
    };
    ManagedDisk::Measured {
        allocated,
        capacity,
        sparse: info.attributes & (SPARSE | COMPRESSED | ENCRYPTED) == SPARSE,
    }
}

fn open_attributes(path: &Path) -> io::Result<fs::File> {
    fs::OpenOptions::new()
        .access_mode(FILE_READ_ATTRIBUTES)
        .custom_flags(OPEN_REPARSE_POINT)
        .open(path)
}

#[derive(Default)]
struct Usage {
    vm_disks: u64,
    vm_state: u64,
    backups: u64,
    other: u64,
    disks: usize,
    backup_disks: usize,
    skipped: usize,
}

impl Usage {
    fn total(&self) -> u64 {
        self.vm_disks + self.vm_state + self.backups + self.other
    }

    fn record(&mut self, relative: &Path, bytes: u64) {
        let mut parts = relative.iter();
        let group = parts.next().unwrap_or_default();
        let disk = parts.next().is_some()
            && parts
                .next()
                .is_some_and(|p| p.eq_ignore_ascii_case(DISK_NAME))
            && parts.next().is_none();
        if group.eq_ignore_ascii_case("vms") {
            if disk {
                self.disks += 1;
                self.vm_disks += bytes;
            } else {
                self.vm_state += bytes;
            }
        } else if group.eq_ignore_ascii_case("engine-backups") {
            self.backup_disks += usize::from(disk);
            self.backups += bytes;
        } else {
            self.other += bytes;
        }
    }
}

fn inventory(base: &Path) -> Result<Usage, String> {
    let mut usage = Usage::default();
    match fs::symlink_metadata(base) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(usage),
        Err(e) => return Err(e.to_string()),
        Ok(_) => checked_dir(base)?,
    }
    let mut dirs = vec![base.to_owned()];
    let mut links = HashSet::new();
    while let Some(dir) = dirs.pop() {
        checked_dir(&dir)?;
        let entries = fs::read_dir(&dir).map_err(|e| e.to_string())?;
        for entry in entries {
            let entry = entry.map_err(|e| e.to_string())?;
            let path = entry.path();
            let Ok(md) = entry.metadata() else {
                usage.skipped += 1;
                continue;
            };
            if md.file_attributes() & REPARSE != 0 {
                usage.skipped += 1;
                continue;
            }
            if md.is_dir() {
                dirs.push(path);
                continue;
            }
            if !md.is_file() {
                usage.skipped += 1;
                continue;
            }
            let Ok(file) = open_attributes(&path) else {
                usage.skipped += 1;
                continue;
            };
            let info = handle_info(&file)?;
            let size = standard_info(&file)?;
            if info.attributes & REPARSE != 0 || size.directory != 0 || size.delete_pending != 0 {
                usage.skipped += 1;
                continue;
            }
            if info.links > 1 && !links.insert((info.volume, info.index_high, info.index_low)) {
                continue;
            }
            usage.record(
                path.strip_prefix(base).map_err(|e| e.to_string())?,
                allocated_bytes(&size)?,
            );
        }
    }
    Ok(usage)
}

// Use AllocationSize rather than EndOfFile: a 64 GiB sparse image may own
// only a handful of clusters. Do not count unwritten holes.
fn allocated_bytes(size: &FileStandardInfo) -> Result<u64, String> {
    u64::try_from(size.allocation_size).map_err(|_| "Invalid allocation".into())
}

pub fn report() -> Result<(), String> {
    let base = runtime_path()?;
    let usage = inventory(&base)?;
    let free = available_bytes(base.parent().ok_or("Missing runtime parent")?)?;
    let gib = |bytes: u64| bytes as f64 / GIB as f64;
    println!("MORPH runtime storage (allocated GiB, excluding development builds)");
    let row = |label: &str, bytes| println!("  {label:<24}{:>8.2}", gib(bytes));
    row(&format!("VM disks ({})", usage.disks), usage.vm_disks);
    row("Other VM state", usage.vm_state);
    row(
        &format!("Backup disks ({}) + state", usage.backup_disks),
        usage.backups,
    );
    row("Other runtime files", usage.other);
    row("Total counted", usage.total());
    if usage.skipped > 0 {
        println!(
            "  Partial inventory: {} inaccessible or special entries skipped",
            usage.skipped
        );
    }
    println!(
        "Volume free: {:.2} GiB; system reserve: {:.2} GiB; above reserve: {:.2} GiB",
        gib(free),
        gib(SYSTEM_RESERVE_BYTES),
        gib(free.saturating_sub(SYSTEM_RESERVE_BYTES))
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sparse_holes_are_not_charged_to_the_host() {
        let mut size = FileStandardInfo {
            allocation_size: 0,
            end_of_file: dynamic::CAPACITY as i64,
            number_of_links: 1,
            delete_pending: 0,
            directory: 0,
        };
        assert_eq!(allocated_bytes(&size).unwrap(), 0);
        size.allocation_size = 4096;
        assert_eq!(allocated_bytes(&size).unwrap(), 4096);
        size.allocation_size = -1;
        assert!(allocated_bytes(&size).is_err());
    }

    #[test]
    fn groups_only_direct_disk_paths_and_counts_backups_separately() {
        let mut usage = Usage::default();
        for (path, bytes) in [
            ("vms/test/disk.raw", 10),
            ("vms/test/experimental-vars.fd", 2),
            ("vms/test/history/disk.raw", 3),
            ("engine-backups/save/disk.raw", 9),
            ("engine-backups/save/verified.json", 1),
            ("probe/disk.raw", 4),
        ] {
            usage.record(Path::new(path), bytes);
        }
        assert_eq!((usage.disks, usage.vm_disks, usage.vm_state), (1, 10, 5));
        assert_eq!((usage.backup_disks, usage.backups), (1, 10));
        assert_eq!((usage.other, usage.total()), (4, 29));
    }

    fn temp_path() -> PathBuf {
        env::temp_dir().join(format!(
            "morph-usage-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ))
    }

    #[test]
    fn managed_inventory_is_shallow_and_metadata_only() {
        let base = temp_path();
        let vms = base.join("vms");
        assert!(managed_inventory_at(&base).unwrap().vms.is_empty());
        assert!(!base.exists());
        fs::create_dir(&base).unwrap();
        assert!(managed_inventory_at(&base).unwrap().vms.is_empty());
        assert!(!vms.exists());
        fs::create_dir_all(vms.join("zeta")).unwrap();
        fs::create_dir_all(vms.join("Alpha")).unwrap();
        fs::create_dir_all(vms.join("ignored name")).unwrap();
        fs::create_dir_all(vms.join("nested").join("subdir")).unwrap();
        let disk = vms.join("Alpha").join(DISK_NAME);
        fs::write(&disk, [0; 8192]).unwrap();
        fs::write(vms.join("not-a-vm"), []).unwrap();

        let inventory = managed_inventory_at(&base).unwrap();
        let names: Vec<_> = inventory.vms.iter().map(|vm| vm.name.as_str()).collect();
        assert_eq!(names, ["Alpha", "nested", "zeta"]);
        assert_eq!(inventory.skipped, 0);
        assert!(matches!(
            inventory.vms[0].disk,
            ManagedDisk::Measured { capacity: 8192, .. }
        ));
        assert_eq!(inventory.vms[1].disk, ManagedDisk::Missing);
        assert_eq!(inventory.vms[2].disk, ManagedDisk::Missing);

        fs::hard_link(disk, base.join("alias")).unwrap();
        assert_eq!(
            managed_inventory_at(&base).unwrap().vms[0].disk,
            ManagedDisk::Unavailable
        );
        fs::remove_dir_all(&base).unwrap();
    }

    #[test]
    fn managed_inventory_rejects_an_invalid_root() {
        let base = temp_path();
        fs::create_dir(&base).unwrap();
        fs::write(base.join("vms"), []).unwrap();
        assert!(managed_inventory_at(&base).is_err());
        fs::remove_dir_all(&base).unwrap();
    }

    #[test]
    fn managed_inventory_does_not_follow_reparse_directories() {
        use std::os::windows::fs::symlink_dir;

        let base = temp_path();
        let vms = base.join("vms");
        let outside = base.join("outside");
        fs::create_dir_all(&vms).unwrap();
        fs::create_dir_all(outside.join("not-managed")).unwrap();
        let link = vms.join("linked");
        match symlink_dir(&outside, &link) {
            Ok(()) => {
                let inventory = managed_inventory_at(&base).unwrap();
                assert!(inventory.vms.is_empty());
                assert_eq!(inventory.skipped, 1);
                fs::remove_dir(link).unwrap();
                fs::remove_dir(&vms).unwrap();
                symlink_dir(&outside, &vms).unwrap();
                assert!(managed_inventory_at(&base).is_err());
                fs::remove_dir(vms).unwrap();
            }
            Err(e) if e.raw_os_error() == Some(1314) => {} // Symlink creation not permitted.
            Err(e) => panic!("Could not create synthetic directory symlink: {e}"),
        }
        fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn missing_root_is_not_created_and_links_are_counted_once() {
        let root = temp_path();
        assert_eq!(inventory(&root).unwrap().total(), 0);
        assert!(!root.exists());
        fs::create_dir(&root).unwrap();
        let file = root.join("data");
        fs::write(&file, [17; 8192]).unwrap();
        let before = inventory(&root).unwrap();
        assert!(before.other >= 8192);
        fs::hard_link(&file, root.join("alias")).unwrap();
        assert_eq!(inventory(&root).unwrap().total(), before.total());
        fs::remove_dir_all(root).unwrap();
    }
}
