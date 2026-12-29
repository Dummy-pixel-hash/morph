mod artifacts;
mod job;
mod manager;
mod native_probe;
mod process;
mod resources;
mod storage;
use resources::BootResources;

use std::{
    env,
    ffi::c_void,
    fs,
    io::{Read, Seek, SeekFrom},
    path::Path,
    process::{Command, ExitCode},
    ptr,
};

#[link(name = "WinHvPlatform")]
unsafe extern "system" {
    fn WHvGetCapability(code: u32, buffer: *mut c_void, size: u32, written: *mut u32) -> i32;
    fn WHvCreatePartition(partition: *mut *mut c_void) -> i32;
    fn WHvSetPartitionProperty(
        partition: *mut c_void,
        code: u32,
        buffer: *const c_void,
        size: u32,
    ) -> i32;
    fn WHvSetupPartition(partition: *mut c_void) -> i32;
    fn WHvCreateVirtualProcessor(partition: *mut c_void, index: u32, flags: u32) -> i32;
    fn WHvDeleteVirtualProcessor(partition: *mut c_void, index: u32) -> i32;
    fn WHvDeletePartition(partition: *mut c_void) -> i32;
}

// WHV_ARM64_IC_PARAMETERS: Windows WHP ABI, with GICv3 and no LPIs.
#[repr(C)]
struct GicParameters {
    mode: u32,
    reserved: u32,
    distributor: u64,
    its_translator: u64,
    reserved2: u32,
    lpi_bits: u32,
    timer_ppi: u32,
    pmu_ppi: u32,
    reserved3: [u32; 6],
}

fn check(hr: i32, operation: &str) -> Result<(), String> {
    if hr < 0 {
        Err(format!("{operation}: HRESULT 0x{:08X}", hr as u32))
    } else {
        Ok(())
    }
}

struct Partition(*mut c_void);
impl Drop for Partition {
    fn drop(&mut self) {
        if !self.0.is_null() {
            unsafe {
                WHvDeletePartition(self.0);
            }
        }
    }
}

fn probe() -> Result<(), String> {
    let mut present = 0u32;
    let mut written = 0u32;
    unsafe {
        check(
            WHvGetCapability(0, (&mut present as *mut u32).cast(), 4, &mut written),
            "WHvGetCapability",
        )?;
        if present == 0 || written != 4 {
            return Err("WHPX reports no available hypervisor".into());
        }
        println!("WHPX: hypervisor present");
        let mut handle = ptr::null_mut();
        check(WHvCreatePartition(&mut handle), "WHvCreatePartition")?;
        let mut partition = Partition(handle);
        println!("WHPX: partition created");
        let count = 1u32;
        check(
            WHvSetPartitionProperty(partition.0, 0x1fff, (&count as *const u32).cast(), 4),
            "set processor count",
        )?;
        let gic = GicParameters {
            mode: 1,
            reserved: 0,
            distributor: 0x0800_0000,
            its_translator: 0x0808_0000,
            reserved2: 0,
            lpi_bits: 0,
            timer_ppi: 27,
            pmu_ppi: 23,
            reserved3: [0; 6],
        };
        check(
            WHvSetPartitionProperty(
                partition.0,
                0x1012,
                (&gic as *const GicParameters).cast(),
                std::mem::size_of::<GicParameters>() as u32,
            ),
            "configure ARM64 GICv3",
        )?;
        check(WHvSetupPartition(partition.0), "WHvSetupPartition")?;
        println!("WHPX: ARM64 partition configured");
        check(
            WHvCreateVirtualProcessor(partition.0, 0, 0),
            "WHvCreateVirtualProcessor",
        )?;
        println!("WHPX: native virtual CPU created (no guest memory allocated)");
        check(
            WHvDeleteVirtualProcessor(partition.0, 0),
            "WHvDeleteVirtualProcessor",
        )?;
        check(WHvDeletePartition(partition.0), "WHvDeletePartition")?;
        partition.0 = ptr::null_mut();
    }
    println!("Probe complete; partition released.");
    Ok(())
}

fn qemu_check(path: &Path) -> Result<(), String> {
    let path = fs::canonicalize(path).map_err(|e| e.to_string())?;
    let mut file = std::fs::File::open(&path).map_err(|e| e.to_string())?;
    let machine = pe_machine(&mut file).ok_or("Invalid Windows PE executable")?;
    if machine != 0xaa64 {
        return Err(format!(
            "QEMU is not native ARM64: PE machine 0x{machine:04X}"
        ));
    }
    drop(file);
    use std::os::windows::process::CommandExt;
    let output = Command::new(&path)
        .creation_flags(process::CREATE_NO_WINDOW)
        .current_dir(path.parent().ok_or("QEMU path has no parent")?)
        .args(["-accel", "help"])
        .output()
        .map_err(|e| e.to_string())?;
    let accelerators = String::from_utf8_lossy(&output.stdout);
    if !output.status.success() || !accelerators.lines().any(|line| line.trim() == "whpx") {
        return Err(format!(
            "QEMU does not report WHPX support: {accelerators}{}",
            String::from_utf8_lossy(&output.stderr)
        ));
    }
    eprintln!("QEMU: native ARM64; WHPX accelerator available");
    Ok(())
}

fn pe_machine(reader: &mut (impl Read + Seek)) -> Option<u16> {
    let mut header = [0u8; 64];
    reader.read_exact(&mut header).ok()?;
    if &header[..2] != b"MZ" {
        return None;
    }
    let offset = u32::from_le_bytes(header[0x3c..0x40].try_into().ok()?) as u64;
    reader.seek(SeekFrom::Start(offset)).ok()?;
    let mut signature = [0u8; 6];
    reader.read_exact(&mut signature).ok()?;
    if &signature[..4] != b"PE\0\0" {
        return None;
    }
    Some(u16::from_le_bytes(signature[4..6].try_into().ok()?))
}

fn boot_machine(tcg: bool, experimental: bool, memory_mib: u64) -> &'static str {
    if tcg && !experimental {
        "virt,gic-version=3,msi=gicv2m,acpi=on"
    } else if memory_mib <= 3072 {
        "virt,gic-version=3,msi=gicv2m,acpi=on,highmem=off"
    } else {
        // virt RAM starts at 1 GiB. Allow RAM above 4 GiB without moving PCI or GIC.
        "virt,gic-version=3,msi=gicv2m,acpi=on,highmem=on,highmem-redists=off,highmem-ecam=off,highmem-mmio=off"
    }
}

// Wire order shared with the wide PlatformDxe patch. No path or raw fw_cfg
// argument is accepted. Absence leaves the guest's preference alone.
const DISPLAY_MODES: [&str; 7] = [
    "640x480",
    "800x600",
    "1024x768",
    "1280x720",
    "1280x800",
    "1600x900",
    "1920x1080",
];

fn display_code(mode: &str) -> Result<u8, &'static str> {
    DISPLAY_MODES
        .iter()
        .position(|&value| value == mode)
        .map(|index| index as u8 + 1)
        .ok_or("Unknown experimental firmware display mode")
}

#[derive(Clone, Copy, Default)]
struct NativeDisplay {
    view: bool,
    d3d11: bool,
    stats: bool,
    firmware_menu: bool,
    display_code: Option<u8>,
}

impl NativeDisplay {
    fn configure_firmware(self, cmd: &mut Command) {
        if self.firmware_menu {
            // ArmVirt's QemuBootOrderLib reads these via fw_cfg. No keys,
            // boot order, firmware image or resolution are supplied here.
            cmd.args(["-boot", "menu=on,splash-time=10000"]);
        } else if let Some(code) = self.display_code {
            cmd.arg("-fw_cfg")
                .arg(format!("name=opt/org.morph/DisplayModeV1,string={code}"));
        }
    }
}

#[derive(Clone, Copy)]
enum BootMedia<'a> {
    Smoke(&'a Path),
    Install(&'a Path),
    InstalledDisk,
}

impl<'a> BootMedia<'a> {
    fn iso(self) -> Option<&'a Path> {
        match self {
            Self::Smoke(path) | Self::Install(path) => Some(path),
            Self::InstalledDisk => None,
        }
    }

    fn system(self) -> bool {
        !matches!(self, Self::Smoke(_))
    }

    fn framebuffer(self, display: NativeDisplay) -> Result<String, String> {
        if display.firmware_menu && display.display_code.is_some() {
            return Err("Choose either firmware setup or a one-boot display mode".into());
        }
        if !display.view {
            if display.d3d11
                || display.stats
                || display.firmware_menu
                || display.display_code.is_some()
            {
                return Err("Graphics options require --experimental-native-view".into());
            }
            return Ok("ramfb".into());
        }
        if !matches!(self, Self::InstalledDisk) {
            return Err("Native display preview requires disk-boot".into());
        }
        let mut device = String::from("ramfb,id=morph-ramfb,x-morph-view=on");
        if display.d3d11 {
            device.push_str(",x-morph-d3d11=on");
        }
        if display.stats {
            device.push_str(",x-morph-stats=on");
        }
        Ok(device)
    }

    fn label(self) -> &'static str {
        match self {
            Self::Smoke(_) => "installer smoke test",
            Self::Install(_) => "installation stage (stop at first reboot)",
            Self::InstalledDisk => "installed disk only (no installer media)",
        }
    }

    fn configure_optical(self, cmd: &mut Command, iso: Option<&Path>) {
        if let Some(path) = iso {
            let path = path.to_string_lossy().replace(',', ",,");
            cmd.arg("-drive")
                .arg(format!(
                    "if=none,media=cdrom,format=raw,readonly=on,id=install,file={path}"
                ))
                .args(["-device", "usb-storage,drive=install,bootindex=1"]);
        }
    }
}

fn nvme_drive(path: &Path, dynamic: bool, system_reserve: Option<u64>) -> String {
    let path = path.to_string_lossy().replace(',', ",,");
    let mut drive =
        String::from("if=none,format=raw,id=private-disk,discard=ignore,detect-zeroes=off,");
    if dynamic {
        drive.push_str(&format!("offset=0,size={},", storage::dynamic::CAPACITY));
    }
    if let Some(reserve) = system_reserve {
        // Older QEMU packages reject this file backend option instead of
        // silently opening the disk without a write-time growth guard.
        drive.push_str(&format!(
            "file.driver=file,file.morph-reserve={reserve},file.filename={path}"
        ));
    } else {
        drive.push_str(&format!("file={path}"));
    }
    drive
}

fn boot_test(
    qemu: &Path,
    media: BootMedia<'_>,
    dir: &Path,
    tcg: bool,
    headless: bool,
    display: NativeDisplay,
    resources: &BootResources,
    experimental_firmware: Option<&Path>,
    private_disk: bool,
    dynamic: bool,
    experimental_hashes: Option<(&str, &str)>,
    experimental_vars: Option<(&Path, &str)>,
    tpm: Option<process::TpmPipes>,
    binding: Option<storage::TpmBinding<'_>>,
) -> Result<(), String> {
    let framebuffer = media.framebuffer(display)?;
    // Installing or booting a populated disk is reserved for an already
    // bound, direct managed system-lab VM on the checked WHPX profile.
    if media.system()
        && (!storage::is_system_lab(dir)
            || !dynamic
            || !private_disk
            || !binding.as_ref().is_some_and(|b| !b.fresh)
            || tpm.is_none()
            || !headless
            || tcg
            || resources.cpus != 2
            || resources.memory_mib != 4096
            || experimental_vars.is_none()
            || experimental_hashes.is_none())
    {
        return Err("System boot requires an existing bound win11-lab VM, sparse NVMe, TPM restore, pinned flash and the headless 4096 MiB dual-WHPX profile".into());
    }
    resources.admit()?;
    if binding.is_some() != (tpm.is_some() && private_disk)
        || (binding.is_some() && resources.memory_mib != 4096)
    {
        return Err("Combined TPM fixture requires private NVMe, TPM pipes and 4096 MiB".into());
    }
    if tpm.is_some()
        && (tcg
            || !headless
            || resources.cpus != 2
            || experimental_vars.is_none()
            || env::var("MORPH_EXPERIMENTAL_DUAL_GATE").as_deref() != Ok("1"))
    {
        return Err("TPM lab requires a headless dual-gate WHPX boot with pinned flash".into());
    }
    if experimental_vars.is_some()
        && (experimental_firmware.is_none() || experimental_hashes.is_none())
    {
        return Err(
            "Experimental persistent flash requires explicit firmware and artifact hash pins"
                .into(),
        );
    }
    let qemu = fs::canonicalize(qemu).map_err(|e| format!("QEMU: {e}"))?;
    let iso = media
        .iso()
        .map(|path| {
            let path = fs::canonicalize(path).map_err(|e| format!("ISO: {e}"))?;
            if !path.is_file() {
                return Err("ISO must be a file".into());
            }
            if media.system() {
                storage::check_existing(&path)?;
            }
            Ok::<_, String>(path)
        })
        .transpose()?;
    let share = qemu
        .parent()
        .ok_or("QEMU path has no parent")?
        .join("share");
    if experimental_firmware.is_some() && !headless {
        return Err("Experimental firmware currently requires --headless; the diagnostic QEMU build has no SDL frontend".into());
    }
    let firmware = match experimental_firmware {
        Some(path) => fs::canonicalize(path).map_err(|e| format!("Experimental firmware: {e}"))?,
        None => share.join("edk2-aarch64-code.fd"),
    };
    if !firmware.is_file() {
        return Err("Missing ARM64 UEFI firmware".into());
    }
    if experimental_firmware.is_some() {
        let (manifest, firmware_digest) = experimental_hashes
            .unwrap_or((artifacts::DEFAULT_MANIFEST, artifacts::DEFAULT_FIRMWARE));
        artifacts::verify(&qemu, &firmware, manifest, firmware_digest)?;
        if display.d3d11 || display.stats {
            artifacts::verify_graphics(&qemu, display.d3d11, display.stats)?;
        }
    } else if experimental_hashes.is_some() {
        return Err("--experimental-hashes requires --experimental-firmware".into());
    }
    let vars_source = if let Some((template, digest)) = experimental_vars {
        let template = fs::canonicalize(template)
            .map_err(|e| format!("Experimental variables template: {e}"))?;
        artifacts::verify_file(&template, digest)?;
        const FLASH_SIZE: u64 = 64 * 1024 * 1024;
        if fs::metadata(&template).map_err(|e| e.to_string())?.len() != FLASH_SIZE
            || fs::metadata(&firmware).map_err(|e| e.to_string())?.len() != FLASH_SIZE
        {
            return Err(
                "Experimental pflash requires paired 64 MiB code and variable images".into(),
            );
        }
        Some(template)
    } else {
        None
    };
    qemu_check(&qemu)?;
    let dir = if private_disk || vars_source.is_some() {
        storage::managed_dir(dir)?
    } else {
        fs::create_dir_all(dir).map_err(|e| e.to_string())?;
        fs::canonicalize(dir).map_err(|e| e.to_string())?
    };
    let _vm_lock = storage::VmLock::acquire(&dir)?;
    storage::check_tpm_profile(&dir, binding.as_ref())?;
    // System inventory is an ISO boot, too. It must not reopen a partial
    // installation under the less restrictive general smoke-test policy.
    let system_reserve = storage::system_reserve(&dir);
    let dynamic_disk = dynamic
        .then(|| storage::dynamic::Disk::open(&dir))
        .transpose()?;
    let disk = if let Some(sparse) = &dynamic_disk {
        sparse.admit(&dir)?;
        if matches!(media, BootMedia::InstalledDisk) {
            sparse.require_content()?;
        } else if system_reserve.is_some() {
            sparse.require_blank()?;
        }
        Some(dir.join("disk.raw"))
    } else if private_disk {
        Some(storage::private_disk(&dir)?)
    } else {
        None
    };
    storage::check_optional(&dir.join("serial.log"))?;
    let persistent_flash = experimental_firmware.is_none() || vars_source.is_some();
    let vars = dir.join(if vars_source.is_some() {
        "experimental-vars.fd"
    } else {
        "vars.fd"
    });
    if persistent_flash {
        storage::check_optional(&vars)?;
        if let (Some((_, vars_digest)), Some((_, code_digest))) =
            (experimental_vars, experimental_hashes)
        {
            storage::bind_experimental_flash(&dir, &vars, code_digest, vars_digest)?;
        }
        let template = match &vars_source {
            Some(path) => path.clone(),
            None => ["edk2-aarch64-vars.fd", "edk2-arm-vars.fd"]
                .into_iter()
                .map(|name| share.join(name))
                .find(|p| p.is_file())
                .ok_or("Missing UEFI variables template")?,
        };
        storage::initialize_flash(&dir, &vars, &template)?;
        if let Some(binding) = binding {
            binding.bind(
                &dir,
                experimental_hashes.ok_or("Missing TPM lab manifest")?.0,
                &vars,
            )?;
        }
    }
    let drive_path = |p: &Path| p.to_string_lossy().replace(',', ",,");
    let mut cmd = Command::new(&qemu);
    cmd.current_dir(qemu.parent().ok_or("QEMU path has no parent")?);
    cmd.arg("-no-user-config")
        .arg("-L")
        .arg(&share)
        .args([
            "-accel",
            if tcg { "tcg,thread=multi" } else { "whpx" },
            "-machine",
            boot_machine(tcg, experimental_firmware.is_some(), resources.memory_mib),
            "-cpu",
            "max",
        ])
        .arg("-smp")
        .arg(resources.cpus.to_string())
        .arg("-m")
        .arg(resources.memory_mib.to_string());
    if experimental_firmware.is_some() {
        eprintln!(
            "WARNING: experimental paired SP804 firmware/QEMU required; launch does not verify guest Secure Boot or TPM status."
        );
    }
    if !persistent_flash {
        cmd.arg("-bios").arg(&firmware);
    } else {
        cmd.arg("-drive")
            .arg(format!(
                "if=pflash,format=raw,readonly=on,file={}",
                drive_path(&firmware)
            ))
            .arg("-drive")
            .arg(format!("if=pflash,format=raw,file={}", drive_path(&vars)));
    }
    cmd.args([
        "-device",
        &framebuffer,
        "-device",
        if experimental_firmware.is_some() {
            "nec-usb-xhci"
        } else {
            "qemu-xhci"
        },
        "-device",
        "usb-kbd",
        "-device",
        "usb-tablet",
    ]);
    display.configure_firmware(&mut cmd);
    media.configure_optical(&mut cmd, iso.as_deref());
    // The guest must exit on its first reboot instead of resetting WHPX in
    // place. The next process rechecks the dual-vCPU clock and bound identity.
    cmd.args(["-nic", "none", "-no-reboot", "-monitor", "none"])
        .arg("-serial")
        .arg(format!("file:{}", dir.join("serial.log").display()))
        .args(["-display", if headless { "none" } else { "sdl" }]);
    if headless {
        cmd.args(["-qmp", "stdio"]);
    }
    if let Some(disk) = &disk {
        let nvme = if matches!(media, BootMedia::InstalledDisk) {
            "nvme,id=morph-nvme,drive=private-disk,serial=MORPH-PRIVATE,bootindex=1"
        } else {
            "nvme,id=morph-nvme,drive=private-disk,serial=MORPH-PRIVATE"
        };
        cmd.arg("-drive")
            .arg(nvme_drive(disk, dynamic, system_reserve))
            .args(["-device", nvme]);
    }
    eprintln!(
        "MORPH: {} MiB, {} vCPU(s), {}, {} ({}, no network at launch).",
        resources.memory_mib,
        resources.cpus,
        media.label(),
        if tcg {
            "TCG diagnostic"
        } else {
            "WHPX, no fallback"
        },
        if dynamic {
            "dynamic 64 GiB NVMe disk"
        } else if private_disk {
            "private NVMe disk"
        } else {
            "no disk"
        }
    );
    let job_memory_mib = resources.memory_mib + 1024;
    eprintln!("MORPH: process-tree committed-memory cap {job_memory_mib} MiB");
    let status = job::run(&mut cmd, job_memory_mib, &dir, tpm, dynamic_disk.as_ref())
        .map_err(|e| format!("QEMU launch or resource enforcement: {e}"))?;
    if !status.success() {
        return Err(format!("QEMU exited: {status}"));
    }
    Ok(())
}

fn run() -> Result<(), String> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    match args.first().and_then(|a| a.to_str()) {
        Some("doctor") | Some("probe") if args.len() == 1 => {
            println!(
                "MORPH {} | {}",
                env!("CARGO_PKG_VERSION"),
                env::consts::ARCH
            );
            probe()
        }
        Some("native-dual-clock") if args.len() == 2 => {
            native_probe::dual_clock::run(args[1].to_str().ok_or("Invalid dual-clock mode")?)
        }
        Some("native-probe") if args.len() == 1 => {
            native_probe::run(false, false, false, false, "")
        }
        Some("native-irq-probe") if args.len() == 2 && args[1] == "--mmu" => {
            native_probe::run(true, true, true, false, "")
        }
        Some("native-irq-probe") if args.len() == 2 && args[1] == "--kick" => {
            native_probe::run(true, true, false, true, "")
        }
        Some("native-irq-probe")
            if args.len() == 2
                && matches!(
                    args[1].to_str(),
                    Some(
                        "--refresh-ctl"
                            | "--refresh-cval"
                            | "--atomic-timer-resume"
                            | "--sync-partition-time"
                            | "--gpa-fault-exit"
                            | "--clock-properties"
                            | "--explicit-clock"
                            | "--refresh-pstate"
                            | "--external-irq"
                            | "--alternate-ppi"
                            | "--physical-timer"
                            | "--split-eoi"
                            | "--trace-timer"
                            | "--toggle-timer"
                            | "--clear-activity"
                            | "--reprogram-timer"
                            | "--mapped-fault"
                            | "--unmapped-write"
                            | "--mapped-write"
                            | "--edge-timer"
                            | "--retry-mmio"
                            | "--sample-ctl"
                            | "--external-with-timer"
                            | "--external-ppi"
                            | "--software-ppi"
                            | "--host-pended-ppi"
                            | "--deadline-pended-ppi"
                            | "--deadline-wfi"
                            | "--deadline-wfi-hires"
                            | "--deadline-wfi-adaptive"
                            | "--deadline-timer-states"
                            | "--native-timer-states"
                            | "--counter-continuity"
                            | "--counter-continuity-kick"
                            | "--counter-reference-time"
                            | "--counter-affinity-first"
                            | "--counter-affinity-last"
                            | "--counter-no-mmio"
                            | "--counter-init"
                            | "--counter-init-offset"
                            | "--clock-default"
                            | "--clock-early"
                            | "--clock-entry"
                            | "--clock-calibrate"
                            | "--bracket-default"
                            | "--bracket-entry"
                            | "--bracket-calibrate"
                            | "--counter-host-sample"
                            | "--counter-host-origin"
                            | "--timer-host-origin"
                            | "--counter-host-tuned"
                            | "--timer-host-ahead-1ms"
                            | "--timer-host-behind-1ms"
                            | "--timer-host-behind-1s"
                            | "--native-wfi"
                            | "--refresh-gic"
                            | "--no-gic"
                            | "--one-then-poll"
                            | "--delayed-first-irq"
                            | "--external-timer-masked"
                            | "--mapped-read"
                    )
                ) =>
        {
            native_probe::run(
                true,
                true,
                false,
                false,
                args[1].to_str().unwrap_or_default(),
            )
        }
        Some("native-irq-probe") if args.len() == 1 => {
            native_probe::run(false, true, false, false, "")
        }
        Some("native-irq-probe") if args.len() == 2 && args[1] == "--batched" => {
            native_probe::run(true, true, false, false, "")
        }
        Some("native-probe") if args.len() == 2 && args[1] == "--batched" => {
            native_probe::run(true, false, false, false, "")
        }
        Some("qemu-check") if args.len() == 2 => qemu_check(Path::new(&args[1])),
        Some("storage-report") if args.len() == 1 => storage::usage::report(),
        Some("manager") => manager::run(&args[1..]),
        Some("disk-info") if args.len() == 2 => {
            storage::dynamic::inspect(args[1].to_str().ok_or("Invalid VM name")?)
        }
        Some("disk-fixture" | "disk-create") if args.len() == 3 && args[2] == "--dynamic" => {
            let name = args[1].to_str().ok_or("Invalid VM name")?;
            storage::dynamic::create(name, args[0] == "disk-fixture")
        }
        Some("disk-fixture") if args.len() == 2 => {
            storage::create_fixture(args[1].to_str().ok_or("Invalid lab VM name")?)
        }
        Some("disk-create") if args.len() == 3 => {
            let name = args[1].to_str().ok_or("Invalid VM name")?;
            let size = args[2]
                .to_str()
                .and_then(|s| s.parse::<u64>().ok())
                .ok_or("Invalid disk size in MiB")?;
            storage::create(name, size)
        }
        Some(mode @ ("boot-test" | "install-boot" | "disk-boot")) => {
            let (media, vm_index) = match mode {
                "disk-boot" if args.len() >= 3 => (BootMedia::InstalledDisk, 2),
                "boot-test" if args.len() >= 4 => (BootMedia::Smoke(Path::new(&args[2])), 3),
                "install-boot" if args.len() >= 4 => (BootMedia::Install(Path::new(&args[2])), 3),
                _ => return Err("Missing boot arguments; see morph --help".into()),
            };
            let mut tcg = false;
            let mut headless = false;
            let mut display = NativeDisplay::default();
            let mut cpus = None;
            let mut memory = None;
            let mut experimental_firmware = None;
            let mut private_disk = false;
            let mut dynamic = false;
            let mut experimental_hashes = None;
            let mut experimental_vars = None;
            let mut tpm = None;
            let mut binding = None;
            let mut flags = args[vm_index + 1..].iter();
            while let Some(flag) = flags.next() {
                match flag.to_str() {
                    Some("--diagnostic-tcg") if !tcg => tcg = true,
                    Some("--headless") if !headless => headless = true,
                    Some("--experimental-native-view") if !display.view => display.view = true,
                    Some("--experimental-native-d3d11") if !display.d3d11 => display.d3d11 = true,
                    Some("--experimental-graphics-stats") if !display.stats => display.stats = true,
                    Some("--experimental-firmware-menu") if !display.firmware_menu => {
                        display.firmware_menu = true
                    }
                    Some("--experimental-display-mode") if display.display_code.is_none() => {
                        let mode = flags
                            .next()
                            .and_then(|s| s.to_str())
                            .ok_or("Missing display mode")?;
                        display.display_code = Some(display_code(mode)?);
                    }
                    Some("--private-disk") if !private_disk => private_disk = true,
                    Some("--dynamic-disk") if !private_disk => {
                        dynamic = true;
                        private_disk = true;
                    }
                    Some("--experimental-tpm-fixture") if binding.is_none() => {
                        let mut next = || {
                            flags
                                .next()
                                .and_then(|s| s.to_str())
                                .ok_or("Incomplete TPM fixture arguments")
                        };
                        let fresh = match next()? {
                            "create" => true,
                            "restore" => false,
                            _ => return Err("Expected TPM fixture create or restore".into()),
                        };
                        binding = Some(storage::TpmBinding {
                            fresh,
                            dynamic: false,
                            id: next()?,
                            worker: next()?,
                        });
                    }
                    Some("--experimental-tpm-pipes") if tpm.is_none() => {
                        let mut next = || {
                            flags
                                .next()
                                .and_then(|s| s.to_str())
                                .and_then(|s| s.parse::<usize>().ok())
                                .ok_or("Invalid TPM pipe handle")
                        };
                        tpm = Some(
                            process::TpmPipes::take(next()?, next()?).map_err(|e| e.to_string())?,
                        );
                    }
                    Some("--experimental-hashes") if experimental_hashes.is_none() => {
                        let manifest = flags
                            .next()
                            .and_then(|s| s.to_str())
                            .filter(|s| artifacts::valid_digest(s))
                            .ok_or("Invalid experimental manifest SHA256")?;
                        let firmware = flags
                            .next()
                            .and_then(|s| s.to_str())
                            .filter(|s| artifacts::valid_digest(s))
                            .ok_or("Invalid experimental firmware SHA256")?;
                        experimental_hashes = Some((manifest, firmware));
                    }
                    Some("--experimental-vars-template") if experimental_vars.is_none() => {
                        let path = Path::new(
                            flags
                                .next()
                                .ok_or("Missing experimental variable image path")?,
                        );
                        let digest = flags
                            .next()
                            .and_then(|s| s.to_str())
                            .filter(|s| artifacts::valid_digest(s))
                            .ok_or("Invalid experimental variable image SHA256")?;
                        experimental_vars = Some((path, digest));
                    }
                    Some("--experimental-firmware") if experimental_firmware.is_none() => {
                        experimental_firmware = Some(Path::new(
                            flags.next().ok_or("Missing experimental firmware path")?,
                        ));
                    }
                    Some("--cpus") if cpus.is_none() => {
                        cpus = Some(
                            flags
                                .next()
                                .and_then(|s| s.to_str())
                                .and_then(|s| s.parse::<u32>().ok())
                                .ok_or("Invalid --cpus value")?,
                        );
                    }
                    Some("--memory-mib") if memory.is_none() => {
                        memory = Some(
                            flags
                                .next()
                                .and_then(|s| s.to_str())
                                .and_then(|s| s.parse::<u64>().ok())
                                .ok_or("Invalid --memory-mib value")?,
                        );
                    }
                    _ => {
                        return Err(format!(
                            "Unknown or repeated option: {}",
                            flag.to_string_lossy()
                        ));
                    }
                }
            }
            if let Some(b) = &mut binding {
                b.dynamic = dynamic;
            }
            let resources = BootResources {
                cpus: cpus.unwrap_or(if tcg || experimental_firmware.is_some() {
                    2
                } else {
                    1
                }),
                memory_mib: memory.unwrap_or(2048),
            };
            boot_test(
                Path::new(&args[1]),
                media,
                Path::new(&args[vm_index]),
                tcg,
                headless,
                display,
                &resources,
                experimental_firmware,
                private_disk,
                dynamic,
                experimental_hashes,
                experimental_vars,
                tpm,
                binding,
            )
        }
        None | Some("--help") => {
            println!(
                "Experimental bound system lab: install-boot <qemu.exe> <windows.iso> <vm-directory> or disk-boot <qemu.exe> <vm-directory>; use the lab TPM controller and pinned profiles."
            );
            println!(
                "morph doctor\nmorph qemu-check <qemu-system-aarch64.exe>\nmorph disk-create <vm-name> <size-MiB | --dynamic>\nmorph disk-info <dynamic-vm-name>\nmorph storage-report\nmorph manager\nmorph boot-test <qemu.exe> <windows.iso> <vm-directory> [--diagnostic-tcg] [--headless] [--cpus N] [--memory-mib N] [--experimental-firmware QEMU_EFI.fd] [--experimental-hashes MANIFEST_SHA256 FIRMWARE_SHA256] [--experimental-vars-template VARS.fd SHA256] [--private-disk | --dynamic-disk]"
            );
            Ok(())
        }
        _ => Err("Unknown arguments; use morph --help".into()),
    }
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("morph: {e}");
            ExitCode::FAILURE
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn virt_ram_can_cross_4g_without_high_devices() {
        for (tcg, experimental) in [(false, false), (false, true), (true, true)] {
            for mib in [2048, 3072] {
                assert!(boot_machine(tcg, experimental, mib).ends_with(",highmem=off"));
            }
            for mib in [3328, 4096, 8192] {
                assert!(boot_machine(tcg, experimental, mib).ends_with(
                    ",highmem=on,highmem-redists=off,highmem-ecam=off,highmem-mmio=off"
                ));
            }
        }
        assert_eq!(
            boot_machine(true, false, 4096),
            "virt,gic-version=3,msi=gicv2m,acpi=on"
        );
    }
    #[test]
    fn guarded_drive_requires_a_file_backend_and_escapes_paths() {
        let path = Path::new("vm,copy/disk.raw");
        let guarded = nvme_drive(path, true, Some(storage::SYSTEM_RESERVE_BYTES));
        assert!(guarded.ends_with("offset=0,size=68719476736,file.driver=file,file.morph-reserve=21474836480,file.filename=vm,,copy/disk.raw"));
        assert!(
            nvme_drive(path, true, None)
                .ends_with("offset=0,size=68719476736,file=vm,,copy/disk.raw")
        );
        assert!(!nvme_drive(path, false, None).contains("size="));
    }

    #[test]
    fn firmware_mode_is_one_digit_disk_only_and_excludes_setup() {
        for (index, mode) in DISPLAY_MODES.iter().enumerate() {
            let mut display = NativeDisplay {
                display_code: Some(display_code(mode).unwrap()),
                ..NativeDisplay::default()
            };
            assert!(BootMedia::InstalledDisk.framebuffer(display).is_err());
            display.view = true;
            assert!(BootMedia::InstalledDisk.framebuffer(display).is_ok());
            assert!(
                BootMedia::Install(Path::new("setup.iso"))
                    .framebuffer(display)
                    .is_err()
            );
            let mut cmd = Command::new("qemu");
            display.configure_firmware(&mut cmd);
            let value = format!("name=opt/org.morph/DisplayModeV1,string={}", index + 1);
            assert_eq!(cmd.get_args().collect::<Vec<_>>(), ["-fw_cfg", &value]);
            display.firmware_menu = true;
            assert!(BootMedia::InstalledDisk.framebuffer(display).is_err());
        }
        for mode in ["default", "7", "1920x1080,file=x", "800x600 ", "3840x2160"] {
            assert!(display_code(mode).is_err());
        }
    }

    #[test]
    fn native_view_is_explicit_and_disk_only() {
        let iso = Path::new("sample.iso");
        for flags in 0..16 {
            let display = NativeDisplay {
                view: flags & 1 != 0,
                d3d11: flags & 2 != 0,
                stats: flags & 4 != 0,
                firmware_menu: flags & 8 != 0,
                display_code: None,
            };
            for media in [BootMedia::Smoke(iso), BootMedia::Install(iso)] {
                assert_eq!(media.framebuffer(display).is_ok(), flags == 0);
            }
            let device = BootMedia::InstalledDisk.framebuffer(display);
            if flags == 0 {
                assert_eq!(device.unwrap(), "ramfb");
            } else if !display.view {
                assert!(device.is_err());
            } else {
                let device = device.unwrap();
                assert!(device.starts_with("ramfb,id=morph-ramfb,x-morph-view=on"));
                assert_eq!(device.contains(",x-morph-d3d11=on"), display.d3d11);
                assert_eq!(device.contains(",x-morph-stats=on"), display.stats);
                let mut cmd = Command::new("qemu");
                display.configure_firmware(&mut cmd);
                let args: Vec<_> = cmd.get_args().collect();
                if display.firmware_menu {
                    assert_eq!(args, ["-boot", "menu=on,splash-time=10000"]);
                } else {
                    assert!(args.is_empty());
                }
            }
        }
    }

    #[test]
    fn disk_boot_omits_optical_devices() {
        let mut cmd = Command::new("qemu");
        let disk = BootMedia::InstalledDisk;
        assert!(disk.iso().is_none() && disk.system());
        disk.configure_optical(&mut cmd, disk.iso());
        assert_eq!(cmd.get_args().count(), 0);

        let iso = Path::new("sample,copy.iso");
        let install = BootMedia::Install(iso);
        assert!(install.system());
        install.configure_optical(&mut cmd, install.iso());
        let args: Vec<_> = cmd.get_args().collect();
        assert_eq!(args[0], "-drive");
        assert_eq!(
            args[1],
            "if=none,media=cdrom,format=raw,readonly=on,id=install,file=sample,,copy.iso"
        );
        assert_eq!(args[3], "usb-storage,drive=install,bootindex=1");
        assert!(!BootMedia::Smoke(iso).system());
    }

    #[test]
    fn pe_parser_validates_architecture() {
        let mut bytes = vec![0u8; 128];
        bytes[..2].copy_from_slice(b"MZ");
        bytes[0x3c..0x40].copy_from_slice(&64u32.to_le_bytes());
        bytes[64..68].copy_from_slice(b"PE\0\0");
        bytes[68..70].copy_from_slice(&0xaa64u16.to_le_bytes());
        assert_eq!(pe_machine(&mut std::io::Cursor::new(&bytes)), Some(0xaa64));
        bytes[68..70].copy_from_slice(&0x8664u16.to_le_bytes());
        assert_eq!(pe_machine(&mut std::io::Cursor::new(&bytes)), Some(0x8664));
        assert_eq!(pe_machine(&mut std::io::Cursor::new(&bytes[..65])), None);
        assert_eq!(pe_machine(&mut std::io::Cursor::new(b"bad")), None);
    }
    #[test]
    fn arm64_gic_abi_layout() {
        assert_eq!(std::mem::size_of::<GicParameters>(), 64);
        assert_eq!(std::mem::align_of::<GicParameters>(), 8);
    }
}
