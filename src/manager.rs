//! Native inventory and optional start consent. Never boots or opens guest data streams.
mod options;

use crate::resources::available_memory_mib;
use crate::storage::{
    SYSTEM_RESERVE_BYTES, is_system_lab,
    usage::{ManagedDisk, ManagedInventory, managed_inventory},
};
use std::{
    cell::RefCell,
    ffi::OsString,
    io::{self, Write},
    path::Path,
    ptr,
};

const LABEL: i32 = 100;
const INVENTORY: i32 = 101;
const STATUS: i32 = 102;
const HEADROOM: i32 = 103;
const REFRESH: i32 = 1; // IDOK: the dialog's default button
const CANCEL: i32 = 2;
const START: i32 = 104;
const SESSION: i32 = 105;
const APPROVED: isize = 104;
// Matches VIEWER_START_MIB in tools/system_boot_lab.py, not the headless gate.
const DESKTOP_LAB_RAM_MIB: u64 = 6144;

fn valid_target(name: &str) -> bool {
    is_system_lab(Path::new(name))
        && name.strip_prefix("win11-lab-").is_some_and(|suffix| {
            (1..=32).contains(&suffix.len())
                && suffix
                    .bytes()
                    .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
        })
}

fn parse_target(args: &[OsString]) -> Result<Option<&str>, String> {
    match args {
        [] => return Ok(None),
        [flag, name] if flag == "--select-start" => {
            if let Some(name) = name.to_str().filter(|name| valid_target(name)) {
                return Ok(Some(name));
            }
        }
        _ => {}
    }
    Err("Expected manager or manager --select-start win11-lab-[a-z0-9-]{1,32}".into())
}

fn eligible(target: &str, inventory: &ManagedInventory, ram: Option<u64>) -> bool {
    ram.is_some_and(|mib| mib >= DESKTOP_LAB_RAM_MIB)
        && inventory.vms.iter().any(|vm| {
            vm.name == target
                && matches!(vm.disk, ManagedDisk::Measured { allocated: 1.., .. })
                && vm
                    .disk
                    .system_required_free_bytes()
                    .is_some_and(|required| {
                        inventory
                            .volume_free_bytes
                            .is_some_and(|free| free >= required)
                    })
        })
}

fn approval_signal(target: Option<&str>, result: isize) -> Option<String> {
    target
        .filter(|_| result == APPROVED)
        .map(|name| format!("MORPH_START_V1 {name}\n"))
}

fn size_label(bytes: u64) -> String {
    for (unit, factor) in [
        ("TiB", 1 << 40),
        ("GiB", 1 << 30),
        ("MiB", 1 << 20),
        ("KiB", 1 << 10),
    ] {
        if bytes >= factor {
            return format!("{:.2} {unit}", bytes as f64 / factor as f64);
        }
    }
    format!("{bytes} B")
}

fn storage_shortfall(free: Option<u64>, required: u64) -> String {
    match free {
        Some(free) if free < required => format!(" — {} short", size_label(required - free)),
        _ => String::new(),
    }
}

fn headroom_text(ram: Option<u64>, free: Option<u64>) -> String {
    let available_ram = ram.map_or_else(|| "unavailable".into(), |mib| format!("{mib} MiB"));
    let ram_shortfall = match ram {
        Some(mib) if mib < DESKTOP_LAB_RAM_MIB => {
            format!(" — {} MiB short", DESKTOP_LAB_RAM_MIB - mib)
        }
        _ => String::new(),
    };
    let volume_free = free.map_or_else(|| "unavailable".into(), size_label);
    let reserve = size_label(SYSTEM_RESERVE_BYTES);
    let reserve_shortfall = storage_shortfall(free, SYSTEM_RESERVE_BYTES);
    format!(
        "Host headroom (not a launch check)\r\n\
         Available host RAM: {available_ram}\r\n\
         Desktop lab + viewer: {DESKTOP_LAB_RAM_MIB} MiB target{ram_shortfall}\r\n\
         Managed volume free: {volume_free}\r\n\
         System reserve: {reserve}{reserve_shortfall}"
    )
}

fn lab_storage_text(disk: &ManagedDisk, free: Option<u64>) -> String {
    let (ManagedDisk::Measured { allocated, .. }, Some(required)) =
        (disk, disk.system_required_free_bytes())
    else {
        return "Lab storage target unavailable.".into();
    };
    let kind = if *allocated == 0 {
        "Empty disk"
    } else {
        "Populated disk"
    };
    let shortfall = if free.is_some() {
        storage_shortfall(free, required)
    } else {
        " — free space unavailable".into()
    };
    format!(
        "{kind}: {} target incl. reserve{shortfall}",
        size_label(required)
    )
}

fn inventory_text(result: Result<ManagedInventory, String>) -> (String, String) {
    let inventory = match result {
        Ok(inventory) => inventory,
        Err(error) => return (error, "Inventory unavailable. Refresh to try again.".into()),
    };
    let mut unavailable = 0;
    let mut rows = inventory
        .vms
        .iter()
        .map(|vm| {
            let disk = match vm.disk {
                ManagedDisk::Measured {
                    allocated,
                    capacity,
                    ..
                } => {
                    format!(
                        "{} allocated / {} capacity",
                        size_label(allocated),
                        size_label(capacity)
                    )
                }
                ManagedDisk::Missing => "No raw disk".into(),
                ManagedDisk::Unavailable => {
                    unavailable += 1;
                    "Disk size unavailable".into()
                }
            };
            let mut row = format!("{}  —  {disk}", vm.name);
            if is_system_lab(Path::new(&vm.name)) {
                row.push_str("\r\n    ");
                row.push_str(&lab_storage_text(&vm.disk, inventory.volume_free_bytes));
            }
            row
        })
        .collect::<Vec<_>>()
        .join("\r\n");
    if rows.is_empty() {
        rows = if inventory.skipped == 0 {
            "No managed VMs found."
        } else {
            "No managed VMs could be listed."
        }
        .into();
    }
    let mut status = format!("Managed VMs: {}", inventory.vms.len());
    if inventory.skipped != 0 {
        status.push_str(&format!("  •  Entries skipped: {}", inventory.skipped));
    }
    if unavailable != 0 {
        status.push_str(&format!("  •  Disk sizes unavailable: {unavailable}"));
    }
    (rows, status)
}

type Window = isize;
type DialogProc = extern "system" fn(Window, u32, usize, isize) -> isize;

#[repr(C)]
#[derive(Default)]
struct Rect {
    left: i32,
    top: i32,
    right: i32,
    bottom: i32,
}
#[repr(C)]
struct MinMaxInfo {
    reserved: [i32; 2],
    max_size: [i32; 2],
    max_position: [i32; 2],
    min_track: [i32; 2],
    max_track: [i32; 2],
}

#[link(name = "kernel32")]
unsafe extern "system" {
    fn GetModuleHandleW(name: *const u16) -> isize;
}

#[link(name = "user32")]
unsafe extern "system" {
    fn DialogBoxIndirectParamW(
        instance: isize,
        template: *const u16,
        owner: Window,
        proc: DialogProc,
        param: isize,
    ) -> isize;
    fn EndDialog(window: Window, result: isize) -> i32;
    fn EnableWindow(window: Window, enable: i32) -> i32;
    fn IsWindowEnabled(window: Window) -> i32;
    fn GetDlgItem(window: Window, id: i32) -> Window;
    fn SetDlgItemTextW(window: Window, id: i32, text: *const u16) -> i32;
    fn GetClientRect(window: Window, rect: *mut Rect) -> i32;
    fn GetDpiForWindow(window: Window) -> u32;
    fn MoveWindow(window: Window, x: i32, y: i32, width: i32, height: i32, repaint: i32) -> i32;
    fn SetProcessDpiAwarenessContext(context: isize) -> i32;
    fn SetDialogDpiChangeBehavior(window: Window, mask: u32, values: u32) -> i32;
}

#[link(name = "comctl32")]
unsafe extern "system" {
    fn SetWindowSubclass(
        window: Window,
        proc: extern "system" fn(Window, u32, usize, isize, usize, usize) -> isize,
        id: usize,
        data: usize,
    ) -> i32;
    fn DefSubclassProc(window: Window, message: u32, wparam: usize, lparam: isize) -> isize;
}

// Windows normally promotes a focused push button to the Enter action.
// Claim Enter without activating; Space, Alt+S and accessibility clicks still work.
extern "system" fn start_proc(
    window: Window,
    message: u32,
    wparam: usize,
    lparam: isize,
    _: usize,
    _: usize,
) -> isize {
    match (message, wparam) {
        (0x0087, 13) => 0x2000 | 4, // WM_GETDLGCODE: DLGC_BUTTON | DLGC_WANTMESSAGE
        (0x0087, _) => 0x2000,      // no default-button promotion on focus
        (0x0100 | 0x0101 | 0x0102, 13) => 0, // VK_RETURN / CR
        _ => unsafe { DefSubclassProc(window, message, wparam, lparam) },
    }
}

// Keep the target on the modal dialog thread, not in a window-message pointer.
thread_local! {
    static TARGET: RefCell<Option<String>> = const { RefCell::new(None) };
}
const WS_POPUP: u32 = 0x80000000;
const WS_CAPTION: u32 = 0x00C00000;
const WS_SYSMENU: u32 = 0x00080000;
const WS_THICKFRAME: u32 = 0x00040000;
const WS_MINIMIZEBOX: u32 = 0x00020000;
const WS_MAXIMIZEBOX: u32 = 0x00010000;
const WS_CHILD: u32 = 0x40000000;
const WS_VISIBLE: u32 = 0x10000000;
const WS_VSCROLL: u32 = 0x00200000;
const WS_TABSTOP: u32 = 0x00010000;
const WS_EX_CLIENTEDGE: u32 = 0x200;
const DS_CENTER: u32 = 0x0800;
const DS_SETFONT: u32 = 0x0040;
const ES_READONLY: u32 = 0x0800;
const ES_AUTOVSCROLL: u32 = 0x0040;
const ES_MULTILINE: u32 = 0x0004;
const BS_DEFPUSHBUTTON: u32 = 1;
const BUTTON: u16 = 0x80;
const EDIT: u16 = 0x81;
const STATIC: u16 = 0x82;

// Standard DLGTEMPLATE/DLGITEMTEMPLATE are packed as WORDs. The template and
// each item start on a DWORD boundary. The dialog manager gives all controls
// the same font, keyboard navigation, and native accessibility support.
#[repr(align(4))]
struct Template<const N: usize>([u16; N]);

type Control<'a> = (i32, u16, &'a str, u32, u32, [u16; 4]);

fn dialog_template<const N: usize>(
    caption: &str,
    style: u32,
    width: u16,
    height: u16,
    controls: &[Control<'_>],
) -> Template<N> {
    let words = |value: u32| [value as u16, (value >> 16) as u16];
    let mut data = Vec::from(words(style));
    data.extend([0, 0, controls.len() as u16, 0, 0, width, height, 0, 0]);
    data.extend(caption.encode_utf16().chain(Some(0)));
    data.push(9); // Segoe UI, points
    data.extend("Segoe UI\0".encode_utf16());
    for &(id, class, label, style, extended, rect) in controls {
        if data.len() % 2 != 0 {
            data.push(0);
        }
        data.extend(words(WS_CHILD | WS_VISIBLE | style));
        data.extend(words(extended));
        data.extend(rect);
        data.extend([id as u16, 0xFFFF, class]);
        data.extend(label.encode_utf16());
        data.extend([0, 0]); // title terminator, no creation data
    }
    let mut template = Template([0; N]);
    template.0[..data.len()].copy_from_slice(&data);
    template
}

fn template(select: bool) -> Template<256> {
    let mut controls = vec![
        (HEADROOM, STATIC, "", 0, 0, [0; 4]),
        (LABEL, STATIC, "&Managed virtual machines", 0, 0, [0; 4]),
        (
            INVENTORY,
            EDIT,
            "",
            WS_TABSTOP | WS_VSCROLL | ES_MULTILINE | ES_AUTOVSCROLL | ES_READONLY,
            WS_EX_CLIENTEDGE,
            [0; 4],
        ),
        (STATUS, STATIC, "", 0, 0, [0; 4]),
        (
            REFRESH,
            BUTTON,
            "&Refresh",
            WS_TABSTOP | BS_DEFPUSHBUTTON,
            0,
            [0; 4],
        ),
    ];
    if select {
        controls.push((SESSION, STATIC, "", 0, 0, [0; 4]));
        controls.push((
            START,
            BUTTON,
            "&Start",
            WS_TABSTOP | 0x08000000, /* WS_DISABLED */
            0,
            [0; 4],
        ));
    }
    let style = WS_POPUP
        | WS_CAPTION
        | WS_SYSMENU
        | WS_THICKFRAME
        | WS_MINIMIZEBOX
        | WS_MAXIMIZEBOX
        | DS_CENTER
        | DS_SETFONT;
    dialog_template(
        "MORPH VM Manager",
        style,
        322,
        if select { 260 } else { 205 },
        &controls,
    )
}

fn selecting(window: Window) -> bool {
    unsafe { GetDlgItem(window, START) != 0 }
}

fn refresh(window: Window) -> bool {
    let start = unsafe { GetDlgItem(window, START) };
    let target = TARGET.with_borrow(Clone::clone);
    let inventory = managed_inventory();
    let free = inventory
        .as_ref()
        .ok()
        .and_then(|data| data.volume_free_bytes);
    let ram = available_memory_mib().ok();
    let headroom = headroom_text(ram, free);
    let set = |id, text: &str| {
        let text: Vec<_> = text.encode_utf16().chain(Some(0)).collect();
        unsafe { SetDlgItemTextW(window, id, text.as_ptr()) != 0 }
    };
    let mut ready = false;
    if start != 0
        && let Some(name) = target.as_deref()
    {
        ready = inventory
            .as_ref()
            .is_ok_and(|data| eligible(name, data, ram));
        let state = if ready { "Ready" } else { "Not ready" };
        ready &= set(
            SESSION,
            &format!(
                "Start: {name}\r\nOffline, 2 vCPUs, 4 GiB RAM, D3D11, local input\r\n60 min, no automatic restarts. {state}."
            ),
        );
    }
    let (rows, status) = inventory_text(inventory);
    for (id, text) in [(HEADROOM, headroom), (INVENTORY, rows), (STATUS, status)] {
        ready &= set(id, &text);
    }
    if start != 0 {
        unsafe { EnableWindow(start, i32::from(ready)) };
    }
    ready
}

fn scale(window: Window) -> impl Fn(i32) -> i32 {
    let dpi = unsafe { GetDpiForWindow(window) } as i32;
    move |px| (px * if dpi == 0 { 96 } else { dpi } + 48) / 96
}

fn layout(window: Window) {
    let mut area = Rect::default();
    if unsafe { GetClientRect(window, &mut area) } == 0 || area.bottom == 0 {
        return;
    }
    let dp = scale(window);
    let margin = dp(12);
    let width = (area.right - 2 * margin).max(0);
    let list_top = dp(137);
    let select = selecting(window);
    let footer = area.bottom - dp(if select { 154 } else { 84 });
    let button = dp(92);
    for (id, x, y, w, h) in [
        (HEADROOM, margin, margin, width, dp(94)),
        (LABEL, margin, dp(113), width, dp(22)),
        (
            INVENTORY,
            margin,
            list_top,
            width,
            (footer - list_top).max(0),
        ),
        (STATUS, margin, footer + dp(7), width, dp(36)),
        (
            REFRESH,
            area.right - margin - button,
            area.bottom - dp(38),
            button,
            dp(28),
        ),
    ] {
        unsafe { MoveWindow(GetDlgItem(window, id), x, y, w, h, 1) };
    }
    if select {
        unsafe {
            MoveWindow(
                GetDlgItem(window, SESSION),
                margin,
                footer + dp(44),
                width,
                dp(68),
                1,
            );
            MoveWindow(
                GetDlgItem(window, START),
                margin,
                area.bottom - dp(38),
                button,
                dp(28),
                1,
            );
        }
    }
}

extern "system" fn dialog_proc(
    window: Window,
    message: u32,
    wparam: usize,
    lparam: isize,
) -> isize {
    match message {
        0x0110 => {
            // WM_INITDIALOG: keep native font scaling; WM_SIZE places the controls.
            const DISABLE_CONTROL_RELAYOUT: u32 = 4;
            unsafe {
                SetDialogDpiChangeBehavior(
                    window,
                    DISABLE_CONTROL_RELAYOUT,
                    DISABLE_CONTROL_RELAYOUT,
                )
            };
            if selecting(window) {
                unsafe {
                    if SetWindowSubclass(GetDlgItem(window, START), start_proc, 1, 0) == 0 {
                        EndDialog(window, -2);
                        return 1;
                    }
                }
            }
            layout(window);
            refresh(window);
            1 // let Windows focus the first tab stop
        }
        0x0005 => {
            // WM_SIZE
            layout(window);
            1
        }
        0x0024 => {
            // WM_GETMINMAXINFO
            let dp = scale(window);
            // This message supplies a writable MINMAXINFO for the duration of the call.
            unsafe {
                (*(lparam as *mut MinMaxInfo)).min_track =
                    [dp(440), dp(if selecting(window) { 420 } else { 350 })]
            };
            1
        }
        0x0111 if wparam == REFRESH as usize => {
            // WM_COMMAND / BN_CLICKED
            refresh(window);
            1
        }
        0x0111 if wparam == START as usize => {
            let button = unsafe { GetDlgItem(window, START) };
            if button != 0
                && lparam == button
                && unsafe { IsWindowEnabled(button) != 0 }
                && refresh(window)
            {
                unsafe { EndDialog(window, APPROVED) };
            }
            1
        }
        0x0010 => {
            // WM_CLOSE
            unsafe { EndDialog(window, 1) };
            1
        }
        0x0111 if wparam == CANCEL as usize => {
            // Escape
            unsafe { EndDialog(window, 1) };
            1
        }
        _ => 0,
    }
}

pub fn run(args: &[OsString]) -> Result<(), String> {
    if args.first().is_some_and(|arg| arg == "--select-options") {
        return options::run(args);
    }
    let target = parse_target(args)?;
    let template = template(target.is_some());
    TARGET.set(target.map(str::to_owned));
    let result = unsafe {
        SetProcessDpiAwarenessContext(-4); // Per Monitor v2; may already be set
        DialogBoxIndirectParamW(
            GetModuleHandleW(ptr::null()),
            template.0.as_ptr(),
            0,
            dialog_proc,
            0,
        )
    };
    TARGET.set(None);
    if result == -2 {
        return Err("Could not initialize Start control".into());
    }
    if result == -1 {
        return Err(format!(
            "Could not open VM Manager: {}",
            io::Error::last_os_error()
        ));
    }
    emit_signal(approval_signal(target, result))
}

fn emit_signal(signal: Option<String>) -> Result<(), String> {
    if let Some(signal) = signal {
        let mut output = io::stdout().lock();
        output
            .write_all(signal.as_bytes())
            .and_then(|_| output.flush())
            .map_err(|e| e.to_string())?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::storage::{dynamic::CAPACITY, usage::ManagedVm};

    const GIB: u64 = 1 << 30;

    #[test]
    fn formats_host_headroom_and_exact_boundaries() {
        let low = headroom_text(Some(6143), Some(20 * GIB - 1));
        assert_eq!(
            low,
            "Host headroom (not a launch check)\r\n\
             Available host RAM: 6143 MiB\r\n\
             Desktop lab + viewer: 6144 MiB target — 1 MiB short\r\n\
             Managed volume free: 20.00 GiB\r\n\
             System reserve: 20.00 GiB — 1 B short"
        );
        let exact = headroom_text(Some(6144), Some(20 * GIB));
        assert!(!exact.contains("short"));
        assert!(!headroom_text(Some(6145), Some(20 * GIB + 1)).contains("short"));
    }

    #[test]
    fn missing_host_metrics_do_not_hide_known_deficits() {
        let missing_ram = headroom_text(None, Some(18 * GIB));
        assert!(missing_ram.contains("Available host RAM: unavailable"));
        assert!(missing_ram.contains("System reserve: 20.00 GiB — 2.00 GiB short"));
        let missing_free = headroom_text(Some(4096), None);
        assert!(missing_free.contains("2048 MiB short"));
        assert!(missing_free.contains("Managed volume free: unavailable"));
        assert!(!headroom_text(None, None).contains("short"));
    }

    #[test]
    fn lab_storage_uses_allocation_and_includes_reserve() {
        for (label, allocated, required) in [
            ("Empty disk", 0, 52),
            ("Populated disk", 3, 23),
            ("Populated disk", 63, 22),
            ("Populated disk", 64, 21),
        ] {
            let disk = ManagedDisk::Measured {
                allocated: allocated * GIB,
                capacity: CAPACITY,
                sparse: true,
            };
            let target = format!("{label}: {required}.00 GiB target incl. reserve");
            assert_eq!(lab_storage_text(&disk, Some(required * GIB)), target);
            assert_eq!(
                lab_storage_text(&disk, Some(required * GIB - 1)),
                format!("{target} — 1 B short")
            );
            assert_eq!(
                lab_storage_text(&disk, None),
                format!("{target} — free space unavailable")
            );
        }
    }

    #[test]
    fn unverified_disk_shapes_do_not_get_lab_storage_targets() {
        for disk in [
            ManagedDisk::Missing,
            ManagedDisk::Unavailable,
            ManagedDisk::Measured {
                allocated: CAPACITY,
                capacity: CAPACITY,
                sparse: false,
            },
            ManagedDisk::Measured {
                allocated: CAPACITY + 1,
                capacity: CAPACITY,
                sparse: true,
            },
            ManagedDisk::Measured {
                allocated: 0,
                capacity: CAPACITY - 1,
                sparse: true,
            },
        ] {
            assert_eq!(
                lab_storage_text(&disk, Some(52 * GIB)),
                "Lab storage target unavailable."
            );
        }
    }

    #[test]
    fn formats_measured_missing_and_unavailable_disks() {
        let (rows, status) = inventory_text(Ok(ManagedInventory {
            vms: vec![
                ManagedVm {
                    name: "alpha".into(),
                    disk: ManagedDisk::Measured {
                        allocated: 4096,
                        capacity: CAPACITY,
                        sparse: true,
                    },
                },
                ManagedVm {
                    name: "beta".into(),
                    disk: ManagedDisk::Missing,
                },
                ManagedVm {
                    name: "gamma".into(),
                    disk: ManagedDisk::Unavailable,
                },
            ],
            skipped: 2,
            ..Default::default()
        }));
        assert_eq!(
            rows,
            "alpha  —  4.00 KiB allocated / 64.00 GiB capacity\r\nbeta  —  No raw disk\r\ngamma  —  Disk size unavailable"
        );
        assert_eq!(
            status,
            "Managed VMs: 3  •  Entries skipped: 2  •  Disk sizes unavailable: 1"
        );
        assert_eq!(size_label(0), "0 B");
    }

    #[test]
    fn empty_partial_and_error_are_distinct() {
        let empty = inventory_text(Ok(ManagedInventory::default()));
        let partial = inventory_text(Ok(ManagedInventory {
            skipped: 1,
            ..Default::default()
        }));
        let error = inventory_text(Err("Access is denied.".into()));
        assert_eq!(empty.0, "No managed VMs found.");
        assert!(partial.1.contains("Entries skipped: 1"));
        assert_eq!(error.0, "Access is denied.");
        assert!(error.1.starts_with("Inventory unavailable."));
    }

    #[test]
    fn adds_storage_hint_to_lab_rows_only() {
        let (rows, _) = inventory_text(Ok(ManagedInventory {
            vms: vec![
                ManagedVm {
                    name: "WIN11-LAB-empty".into(),
                    disk: ManagedDisk::Measured {
                        allocated: 0,
                        capacity: CAPACITY,
                        sparse: true,
                    },
                },
                ManagedVm {
                    name: "other".into(),
                    disk: ManagedDisk::Missing,
                },
                ManagedVm {
                    name: "win11-lab-missing".into(),
                    disk: ManagedDisk::Missing,
                },
            ],
            volume_free_bytes: Some(51 * GIB),
            ..Default::default()
        }));
        assert!(rows.contains("Empty disk: 52.00 GiB target incl. reserve — 1.00 GiB short"));
        assert!(rows.contains("other  —  No raw disk\r\nwin11-lab-missing  —  No raw disk\r\n    Lab storage target unavailable."));
    }

    #[test]
    fn restricts_selection_and_emits_only_explicit_approval() {
        assert_eq!(parse_target(&[]).unwrap(), None);
        let flag = OsString::from("--select-start");
        let name = "win11-lab-a0-";
        let args = [flag.clone(), name.into()];
        let target = parse_target(&args).unwrap();
        assert_eq!(target, Some(name));
        assert!(
            parse_target(&[flag.clone(), format!("win11-lab-{}", "z".repeat(32)).into()]).is_ok()
        );
        for bad in [
            "win11-lab-",
            "win11-lab-A",
            "win11-lab-a_b",
            "win11-lab-a\n",
            "../win11-lab-a",
            "win11-lab-a/b",
            "other",
            "win11-lab-123456789012345678901234567890123",
        ] {
            assert!(parse_target(&[flag.clone(), bad.into()]).is_err());
        }
        assert!(parse_target(std::slice::from_ref(&flag)).is_err());
        assert!(parse_target(&["--start".into(), name.into()]).is_err());
        assert!(parse_target(&[flag, name.into(), "--yes".into()]).is_err());
        for result in [-2, -1, 0, 1, 2] {
            assert_eq!(approval_signal(target, result), None);
        }
        assert_eq!(approval_signal(None, APPROVED), None);
        assert_eq!(
            approval_signal(target, APPROVED).as_deref(),
            Some("MORPH_START_V1 win11-lab-a0-\n")
        );
    }

    #[test]
    fn start_needs_exact_populated_lab_and_current_headroom() {
        let name = "win11-lab-test";
        let measured = |allocated, capacity, sparse| ManagedDisk::Measured {
            allocated,
            capacity,
            sparse,
        };
        let mut data = ManagedInventory {
            vms: vec![ManagedVm {
                name: name.into(),
                disk: measured(GIB, CAPACITY, true),
            }],
            volume_free_bytes: Some(23 * GIB),
            ..Default::default()
        };
        let ram = Some(6144);
        assert!(eligible(name, &data, ram));
        assert!(!eligible("win11-lab-Test", &data, ram));
        assert!(!eligible("win11-lab-other", &data, ram));
        assert!(!eligible(name, &data, None));
        assert!(!eligible(name, &data, Some(6143)));
        for free in [None, Some(23 * GIB - 1)] {
            data.volume_free_bytes = free;
            assert!(!eligible(name, &data, ram));
        }
        data.volume_free_bytes = Some(64 * GIB);
        for disk in [
            ManagedDisk::Missing,
            ManagedDisk::Unavailable,
            measured(0, CAPACITY, true),
            measured(GIB, CAPACITY - 1, true),
            measured(GIB, CAPACITY, false),
            measured(CAPACITY + 1, CAPACITY, true),
        ] {
            data.vms[0].disk = disk;
            assert!(!eligible(name, &data, ram));
        }
    }

    #[test]
    fn builds_aligned_dialog_template() {
        let template = template(false);
        assert_eq!(super::template(true).0[4], 7);
        assert_eq!(template.0.as_ptr().addr() % std::mem::size_of::<u32>(), 0);
        assert_eq!(template.0[4], 5);
    }
}
