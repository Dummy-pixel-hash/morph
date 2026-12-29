//! The V2 consent dialog edits one start, never the guest or host preferences.
use super::{
    APPROVED, BS_DEFPUSHBUTTON, BUTTON, CANCEL, DESKTOP_LAB_RAM_MIB, DS_CENTER, DS_SETFONT,
    DialogBoxIndirectParamW, EnableWindow, EndDialog, GetDlgItem, GetModuleHandleW,
    IsWindowEnabled, LABEL, REFRESH, SESSION, START, STATIC, SetDlgItemTextW,
    SetProcessDpiAwarenessContext, SetWindowSubclass, Template, WS_CAPTION, WS_POPUP, WS_SYSMENU,
    WS_TABSTOP, WS_VSCROLL, Window, available_memory_mib, dialog_template, eligible, emit_signal,
    lab_storage_text, managed_inventory, start_proc, valid_target,
};
use std::{cell::Cell, cell::RefCell, ffi::OsString, io, ptr};

const MODES: [&str; 8] = [
    "default",
    "640x480",
    "800x600",
    "1024x768",
    "1280x720",
    "1280x800",
    "1600x900",
    "1920x1080",
];

#[derive(Clone, Debug, PartialEq, Eq)]
struct Request {
    target: String,
    network: bool,
    clipboard: bool,
    direct: bool,
    wide: bool,
    saved_mode: usize,
    saved_network: bool,
    saved_clipboard: bool,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Choice {
    mode: &'static str,
    network: bool,
    clipboard: bool,
    remember: bool,
}

fn bit(value: &OsString) -> Option<bool> {
    match value.to_str()? {
        "0" => Some(false),
        "1" => Some(true),
        _ => None,
    }
}

impl Request {
    fn parse(args: &[OsString]) -> Option<Self> {
        let [flag, target, caps, mode, network, clipboard] = args else {
            return None;
        };
        let target = target.to_str()?;
        if flag != "--select-options" || !valid_target(target) {
            return None;
        }
        let caps = caps.to_str()?.as_bytes();
        let (&[net @ (b'0' | b'1'), clip @ (b'0' | b'1' | b'd')]
        | &[net @ (b'0' | b'1'), clip @ (b'0' | b'1' | b'd'), b'w']) = caps
        else {
            return None;
        };
        let mode = mode.to_str()?;
        Some(Self {
            target: target.into(),
            network: net == b'1',
            clipboard: clip != b'0',
            direct: clip == b'd',
            wide: caps.len() == 3,
            saved_mode: MODES.iter().position(|m| *m == mode)?,
            saved_network: bit(network)?,
            saved_clipboard: bit(clipboard)?,
        })
    }

    fn modes(&self) -> &'static [&'static str] {
        if self.wide { &MODES } else { &MODES[..4] }
    }

    fn initial_mode(&self) -> usize {
        // Capabilities can change since the preference was saved.
        if self.saved_mode < self.modes().len() {
            self.saved_mode
        } else {
            0
        }
    }

    fn mode(&self, index: isize) -> Option<&'static str> {
        self.modes().get(usize::try_from(index).ok()?).copied()
    }

    fn choose(
        &self,
        mode: isize,
        network: bool,
        clipboard: bool,
        remember: bool,
    ) -> Option<Choice> {
        Some(Choice {
            mode: self.mode(mode)?,
            network: self.network && network,
            clipboard: self.clipboard && clipboard,
            remember,
        })
    }

    fn signal(&self, result: isize, choice: Option<Choice>) -> Option<String> {
        let choice = choice.filter(|_| result == APPROVED)?;
        Some(format!(
            "MORPH_START_V{} {} {} {} {} {}\n",
            if self.direct { 3 } else { 2 },
            self.target,
            choice.mode,
            u8::from(choice.network),
            u8::from(choice.clipboard),
            u8::from(choice.remember),
        ))
    }
}

const MODE: i32 = 200;
const GUIDE: i32 = 201;
const NETWORK: i32 = 202;
const NETWORK_DETAIL: i32 = 203;
const CLIPBOARD: i32 = 204;
const CLIPBOARD_DETAIL: i32 = 205;
const REMEMBER: i32 = 206;
const REMEMBER_DETAIL: i32 = 207;
const COMBOBOX: u16 = 0x85;
const CBS_DROPDOWNLIST: u32 = 3;
const BS_AUTOCHECKBOX: u32 = 3;
const WS_DISABLED: u32 = 0x08000000;
const CB_ADDSTRING: u32 = 0x0143;
const CB_GETCURSEL: u32 = 0x0147;
const CB_SETCURSEL: u32 = 0x014E;
const CBN_SELCHANGE: usize = 1;
const CBN_CLOSEUP: usize = 8;

#[link(name = "user32")]
unsafe extern "system" {
    fn SendDlgItemMessageW(
        window: Window,
        id: i32,
        message: u32,
        wparam: usize,
        lparam: isize,
    ) -> isize;
    fn IsDlgButtonChecked(window: Window, id: i32) -> u32;
}

thread_local! {
    static REQUEST: RefCell<Option<Request>> = const { RefCell::new(None) };
    static CHOICE: Cell<Option<Choice>> = const { Cell::new(None) };
}

fn template(request: &Request) -> Template<1024> {
    let text = |id, label, rect| (id, STATIC, label, 0, 0, rect);
    let button = |id, label, style, rect| (id, BUTTON, label, WS_TABSTOP | style, 0, rect);
    let sharing = |available| BS_AUTOCHECKBOX | if available { 0 } else { WS_DISABLED };
    dialog_template(
        "MORPH VM Manager — Start options",
        WS_POPUP | WS_CAPTION | WS_SYSMENU | DS_CENTER | DS_SETFONT,
        340,
        234,
        &[
            text(SESSION, "", [8, 8, 324, 37]),
            text(LABEL, "Preferred &firmware resolution:", [8, 51, 133, 10]),
            (
                MODE,
                COMBOBOX,
                "",
                WS_TABSTOP | WS_VSCROLL | CBS_DROPDOWNLIST,
                0,
                [144, 48, 188, 124],
            ),
            text(GUIDE, "", [8, 67, 324, 36]),
            button(
                NETWORK,
                if request.saved_network {
                    "Allow &Internet (previously saved on)"
                } else {
                    "Allow &Internet"
                },
                sharing(request.network),
                [8, 106, 324, 12],
            ),
            text(
                NETWORK_DETAIL,
                if request.network {
                    "Outbound via NAT/NCM, including reachable LAN and VPN devices."
                } else {
                    "Internet is unavailable for this lab."
                },
                [20, 120, 312, 17],
            ),
            button(
                CLIPBOARD,
                if request.direct && request.saved_clipboard {
                    "Share &text both ways with Ctrl+C / Ctrl+V (previously on)"
                } else if request.direct {
                    "Share &text both ways with Ctrl+C / Ctrl+V"
                } else if request.saved_clipboard {
                    "Allow &two-way clipboard (previously saved on)"
                } else {
                    "Allow &two-way clipboard"
                },
                sharing(request.clipboard),
                [8, 140, 324, 12],
            ),
            text(
                CLIPBOARD_DETAIL,
                if request.direct {
                    "Lets this VM read and replace new clipboard text. Avoid secrets.\r\nFirst use in Windows: open MORPH TOOLS → SHARE.EXE."
                } else if request.clipboard {
                    "Open MORPH TOOLS → SHARE.EXE in Windows. Approve on both sides."
                } else {
                    "Clipboard sharing is unavailable for this lab."
                },
                [20, 154, 312, 17],
            ),
            button(
                REMEMBER,
                "R&emember these options",
                BS_AUTOCHECKBOX,
                [8, 174, 324, 12],
            ),
            text(
                REMEMBER_DETAIL,
                "Unchecked clears saved choices on Start. Sharing always needs fresh approval.",
                [20, 188, 312, 17],
            ),
            button(REFRESH, "&Refresh", BS_DEFPUSHBUTTON, [8, 210, 62, 16]),
            button(START, "&Start", WS_DISABLED, [200, 210, 62, 16]),
            button(CANCEL, "Cancel", 0, [270, 210, 62, 16]),
        ],
    )
}

fn wide(text: &str) -> Vec<u16> {
    text.encode_utf16().chain(Some(0)).collect()
}

fn set_text(window: Window, id: i32, text: &str) -> bool {
    unsafe { SetDlgItemTextW(window, id, wide(text).as_ptr()) != 0 }
}

fn mode_selection(window: Window) -> isize {
    unsafe { SendDlgItemMessageW(window, MODE, CB_GETCURSEL, 0, 0) }
}

fn update_guide(window: Window, request: &Request) -> bool {
    let Some(mode) = request.mode(mode_selection(window)) else {
        return false;
    };
    let text = match mode {
        "default" if request.saved_mode >= request.modes().len() =>
            "The saved widescreen mode is unavailable. Firmware default leaves the current firmware setting as-is.".into(),
        "default" => "Firmware default leaves the current firmware setting as-is.".into(),
        mode if request.wide => format!(
            "Request {mode} for this boot only. Windows may choose a different mode."
        ),
        mode => format!(
            "At startup press Esc or F2 → EFI Firmware Setup → Device Manager → OVMF Platform Configuration. Choose {mode} under Change Preferred Resolution for Next Boot, then Commit Changes and Exit."
        ),
    };
    set_text(window, GUIDE, &text)
}

fn initialize(window: Window, request: &Request) -> bool {
    for (i, mode) in request.modes().iter().enumerate() {
        let label = wide(if *mode == "default" {
            "Firmware default"
        } else {
            mode
        });
        if unsafe { SendDlgItemMessageW(window, MODE, CB_ADDSTRING, 0, label.as_ptr() as isize) }
            != i as isize
        {
            return false;
        }
    }
    let selected = request.initial_mode();
    // Native auto-checkboxes start unchecked. Saved shares only affect the captions.
    let initialized = unsafe {
        SendDlgItemMessageW(window, MODE, CB_SETCURSEL, selected, 0) == selected as isize
            && SetWindowSubclass(GetDlgItem(window, START), start_proc, 1, 0) != 0
    };
    initialized && update_guide(window, request)
}

fn refresh(window: Window, request: &Request) -> bool {
    let ram = available_memory_mib().ok();
    let inventory = managed_inventory();
    let ready = inventory
        .as_ref()
        .is_ok_and(|data| eligible(&request.target, data, ram));
    let storage = match &inventory {
        Ok(data) => data
            .vms
            .iter()
            .find(|vm| vm.name == request.target)
            .map_or_else(
                || "Target not found in managed inventory.".into(),
                |vm| lab_storage_text(&vm.disk, data.volume_free_bytes),
            ),
        Err(_) => "Managed inventory unavailable. Refresh to try again.".into(),
    };
    let ram = ram.map_or_else(
        || "unavailable".into(),
        |ram| format!("{ram} MiB available"),
    );
    let state = if ready { "Ready" } else { "Not ready" };
    let ready = set_text(
        window,
        SESSION,
        &format!(
            "Start: {}\r\n2 vCPUs, 4 GiB RAM, D3D11, local input; 60 min, no auto-restart.\r\n\
         {state}. Host RAM: {ram} ({DESKTOP_LAB_RAM_MIB} MiB needed).\r\n{storage}",
            request.target,
        ),
    ) && ready;
    unsafe { EnableWindow(GetDlgItem(window, START), i32::from(ready)) };
    ready
}

extern "system" fn dialog_proc(
    window: Window,
    message: u32,
    wparam: usize,
    lparam: isize,
) -> isize {
    match message {
        0x0110 => {
            // WM_INITDIALOG. Controls use dialog units and Win32's native DPI relayout.
            if let Some(request) = REQUEST.with_borrow(Clone::clone)
                && initialize(window, &request)
            {
                refresh(window, &request);
            } else {
                unsafe { EndDialog(window, -2) };
            }
            1
        }
        0x0111 if wparam == REFRESH as usize => {
            if let Some(request) = REQUEST.with_borrow(Clone::clone) {
                refresh(window, &request);
            }
            1
        }
        0x0111
            if wparam & 0xFFFF == MODE as usize
                && matches!(wparam >> 16, CBN_SELCHANGE | CBN_CLOSEUP) =>
        {
            if let Some(request) = REQUEST.with_borrow(Clone::clone) {
                update_guide(window, &request);
            }
            1
        }
        0x0111 if wparam == START as usize => {
            let button = unsafe { GetDlgItem(window, START) };
            if button != 0
                && lparam == button
                && unsafe { IsWindowEnabled(button) != 0 }
                && let Some(request) = REQUEST.with_borrow(Clone::clone)
                && refresh(window, &request)
                && update_guide(window, &request)
            {
                let checked = |id| unsafe { IsDlgButtonChecked(window, id) == 1 };
                if let Some(choice) = request.choose(
                    mode_selection(window),
                    checked(NETWORK),
                    checked(CLIPBOARD),
                    checked(REMEMBER),
                ) {
                    CHOICE.set(Some(choice));
                    unsafe { EndDialog(window, APPROVED) };
                }
            }
            1
        }
        0x0010 => {
            unsafe { EndDialog(window, 1) };
            1
        }
        0x0111 if wparam == CANCEL as usize => {
            unsafe { EndDialog(window, 1) };
            1
        }
        _ => 0,
    }
}

pub(super) fn run(args: &[OsString]) -> Result<(), String> {
    let request = Request::parse(args).ok_or(
        "Expected manager --select-options <vm> <caps> <saved-mode> <saved-network> <saved-clipboard>",
    )?;
    let template = template(&request);
    REQUEST.set(Some(request.clone()));
    CHOICE.set(None);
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
    REQUEST.set(None);
    let choice = CHOICE.take();
    match result {
        -2 => Err("Could not initialize Start options".into()),
        -1 => Err(format!(
            "Could not open VM Manager: {}",
            io::Error::last_os_error()
        )),
        _ => emit_signal(request.signal(result, choice)),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn argv(caps: &str, mode: &str, net: &str, clip: &str) -> Vec<OsString> {
        ["--select-options", "win11-lab-v2", caps, mode, net, clip]
            .map(OsString::from)
            .into()
    }

    #[test]
    fn validates_exact_argv() {
        let mut args = argv("11w", "1920x1080", "1", "0");
        assert!(Request::parse(&args).is_some());
        for (index, invalid) in [
            (0, "--select-start"),
            (1, "WIN11-LAB-v2"),
            (1, "win11-lab-a/b"),
            (1, "win11-lab-x\nextra"),
            (1, "win11-lab-"),
            (2, "1"),
            (2, "111"),
            (2, "11W"),
            (2, "11ww"),
            (2, "21w"),
            (2, "10 w"),
            (2, "w11"),
            (3, "1280×720"),
            (3, "1920x1200"),
            (4, "true"),
            (5, "01"),
        ] {
            let mut bad = args.clone();
            bad[index] = invalid.into();
            assert!(Request::parse(&bad).is_none(), "accepted {bad:?}");
        }
        assert!(Request::parse(&args[..5]).is_none());
        args.push("extra".into());
        assert!(Request::parse(&args).is_none());
    }

    #[test]
    fn direct_consent_is_a_distinct_protocol_and_never_implicit() {
        for caps in ["0d", "1dw"] {
            let request = Request::parse(&argv(caps, "default", "1", "1")).unwrap();
            assert!(request.clipboard && request.direct);
            for checked in [false, true] {
                let choice = request.choose(0, false, checked, false);
                assert_eq!(request.signal(1, choice), None);
                assert_eq!(
                    request.signal(APPROVED, choice),
                    Some(format!(
                        "MORPH_START_V3 win11-lab-v2 default 0 {} 0\n",
                        u8::from(checked)
                    ))
                );
            }
        }
    }

    #[test]
    fn widest_mode_requires_capability_even_if_saved() {
        for (caps, count) in [("11", 4), ("00w", 8)] {
            for (index, mode) in MODES.iter().enumerate() {
                let request = Request::parse(&argv(caps, mode, "0", "0")).unwrap();
                assert_eq!(
                    request.initial_mode(),
                    if index < count { index } else { 0 }
                );
                assert_eq!(request.modes(), &MODES[..count]);
                assert_eq!(
                    request
                        .choose(index as isize, false, false, false)
                        .map(|c| c.mode),
                    (index < count).then_some(*mode)
                );
                assert!(request.choose(-1, false, false, false).is_none());
                assert!(
                    request
                        .choose(count as isize, false, false, false)
                        .is_none()
                );
            }
        }
    }

    #[test]
    fn only_explicit_approval_and_checks_emit_sharing_bits() {
        for (caps, net, clip) in [("00", 0, 0), ("01", 0, 1), ("10", 1, 0), ("11w", 1, 1)] {
            let request = Request::parse(&argv(caps, "800x600", "1", "1")).unwrap();
            let request_choice = |checked, remember| {
                request.choose(request.initial_mode() as isize, checked, checked, remember)
            };
            let offline = request_choice(false, false);
            assert_eq!(
                request.signal(APPROVED, offline).as_deref(),
                Some("MORPH_START_V2 win11-lab-v2 800x600 0 0 0\n")
            );
            let explicit = request_choice(true, true);
            let expected = format!("MORPH_START_V2 win11-lab-v2 800x600 {net} {clip} 1\n");
            assert_eq!(request.signal(APPROVED, explicit), Some(expected));
            assert_eq!(request.signal(1, explicit), None);
            assert_eq!(request.signal(-1, explicit), None);
            assert_eq!(request.signal(APPROVED, None), None);
        }
    }

    #[test]
    fn native_template_has_room_for_longest_labels() {
        for caps in ["11", "00w", "1d", "0dw"] {
            let request = Request::parse(&argv(caps, "default", "1", "1")).unwrap();
            let template = template(&request);
            assert_eq!(template.0[4], 13);
        }
    }
}
