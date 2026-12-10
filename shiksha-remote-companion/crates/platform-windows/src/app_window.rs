//! The companion's own window: what a person sees when they double-click it.
//!
//! The companion started life as a console program run from `.cmd` launchers. Started with
//! no arguments, it now opens this small window instead: it shows whether the computer is
//! paired, a "Pair this computer" button and the pairing code, and once running, whether
//! remote control is available and whether the screen is being shared.
//!
//! Everything a person reads comes from [`render`], which is plain data and unit-tested.
//! The Win32 part only draws what `render` returns. Consent is NOT asked here: pairing and
//! control keep their own native confirmation windows (`window.rs`), whose provenance
//! checks this window must not weaken.

/// What the companion is doing, as far as the window is concerned.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Phase {
    Starting,
    /// Not linked to an account yet: the Pair button is offered.
    NotPaired,
    /// Pairing; `code` once the server has issued one.
    Pairing { code: Option<String> },
    Running { control: bool, sharing: bool },
    /// The companion has stopped; the text says why.
    Stopped(String),
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct AppView {
    pub phase: Phase,
    /// An extra line, e.g. "Shiksha is not reachable yet; retrying." Empty for none.
    pub note: String,
    /// The emergency Stop shortcut, once registered.
    pub stop_shortcut: String,
}

impl AppView {
    pub fn starting() -> Self {
        Self { phase: Phase::Starting, note: String::new(), stop_shortcut: String::new() }
    }
}

/// What the window shows for a view.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Display {
    pub headline: String,
    pub body: String,
    /// Shown large; empty hides it.
    pub code: String,
    pub show_pair: bool,
}

pub const TITLE: &str = "Shiksha Companion";

pub fn render(v: &AppView) -> Display {
    let (headline, mut body, code, show_pair) = match &v.phase {
        Phase::Starting => ("Starting…".to_string(), "Connecting to Shiksha.".to_string(), String::new(), false),
        Phase::NotPaired => (
            "Link this computer to your Shiksha account".to_string(),
            "Click \u{201C}Pair this computer\u{201D} and a code will appear here. Then, in your \
             Shiksha class, click \u{201C}Set up remote assistance\u{201D}, type the code, and \
             confirm the pairing on this computer."
                .to_string(),
            String::new(),
            true,
        ),
        Phase::Pairing { code: None } => ("Getting a pairing code…".to_string(), String::new(), String::new(), false),
        Phase::Pairing { code: Some(c) } => (
            "Enter this code in Shiksha".to_string(),
            "In your Shiksha class, click \u{201C}Set up remote assistance\u{201D} and type this \
             code under \u{201C}Pairing code from the companion app\u{201D}. This computer will \
             then ask you to confirm."
                .to_string(),
            c.clone(),
            false,
        ),
        Phase::Running { control, sharing } => {
            let headline = if *sharing { "Your screen is being shared" } else { "Ready" };
            let mut b = String::from(
                "Keep this window open during class. Your screen is shared only when you choose \
                 to share it in a Shiksha class, and nobody can control this computer unless you \
                 allow it, each time.",
            );
            b.push_str("\n\n");
            b.push_str(if *control {
                "Remote control: available."
            } else {
                "Remote control: not available on this computer (screen sharing only)."
            });
            if !v.stop_shortcut.is_empty() && *control {
                b.push_str(&format!("\nTo stop control at any time, press {}.", v.stop_shortcut));
            }
            (headline.to_string(), b, String::new(), false)
        }
        Phase::Stopped(why) => ("Shiksha Companion has stopped".to_string(), why.clone(), String::new(), false),
    };
    if !v.note.is_empty() {
        if !body.is_empty() {
            body.push_str("\n\n");
        }
        body.push_str(&v.note);
    }
    Display { headline, body, code, show_pair }
}

/// Plain words for the companion's errors, for people rather than operators.
pub fn friendly_error(e: &str) -> String {
    if e.contains("credentials are no longer usable") {
        "This computer is no longer linked to a Shiksha account (it was removed, or the link \
         expired). Close this window and open Shiksha Companion again to pair it."
            .to_string()
    } else if e.contains("is not the Shiksha collaboration API") {
        "This copy of Shiksha Companion points at the wrong server. Download it again from Shiksha."
            .to_string()
    } else {
        format!("Something went wrong: {e}\n\nClose this window and open Shiksha Companion again.")
    }
}

/// Plain words for a pairing that did not finish.
pub fn pairing_failed(e: &str) -> String {
    let lower = e.to_ascii_lowercase();
    let why = if lower.contains("notsent") || lower.contains("error sending") || lower.contains("transport") || lower.contains("connect") || lower.contains("timed out") || lower.contains("dns") {
        "Shiksha could not be reached. Check this computer's internet connection.".to_string()
    } else if lower.contains("expired") || lower.contains("gone") {
        "The code expired before it was entered.".to_string()
    } else if lower.contains("denied") || lower.contains("declined") || lower.contains("notconfirmed") || lower.contains("owner") {
        "Pairing was not confirmed on this computer.".to_string()
    } else {
        // The error arrives Debug-printed twice, so its quotes are escaped: code: \"x\"
        match e.split("code: \\\"").nth(1).and_then(|r| r.split('\\').next()).filter(|c| !c.is_empty()) {
            Some(code) => format!("Shiksha refused it ({code})."),
            None => format!("Something went wrong ({e})."),
        }
    };
    format!("Pairing did not finish. {why} You can try again.")
}

#[cfg(test)]
mod tests {
    use super::*;

    fn view(phase: Phase) -> AppView {
        AppView { phase, note: String::new(), stop_shortcut: "Ctrl+Alt+Shift+F12".into() }
    }

    #[test]
    fn only_an_unpaired_computer_offers_the_pair_button() {
        assert!(render(&view(Phase::NotPaired)).show_pair);
        for p in [
            Phase::Starting,
            Phase::Pairing { code: None },
            Phase::Pairing { code: Some("ABCD-1234".into()) },
            Phase::Running { control: true, sharing: false },
            Phase::Stopped("x".into()),
        ] {
            assert!(!render(&view(p.clone())).show_pair, "{p:?}");
        }
    }

    #[test]
    fn the_code_is_shown_only_while_pairing() {
        assert_eq!(render(&view(Phase::Pairing { code: Some("ABCD-1234".into()) })).code, "ABCD-1234");
        assert_eq!(render(&view(Phase::Running { control: true, sharing: true })).code, "");
        assert_eq!(render(&view(Phase::NotPaired)).code, "");
    }

    #[test]
    fn running_says_plainly_whether_control_is_available() {
        let on = render(&view(Phase::Running { control: true, sharing: false }));
        assert!(on.body.contains("Remote control: available."));
        assert!(on.body.contains("Ctrl+Alt+Shift+F12"));
        let off = render(&view(Phase::Running { control: false, sharing: false }));
        assert!(off.body.contains("not available"));
        assert!(!off.body.contains("Ctrl+Alt+Shift+F12"), "no stop shortcut when there is nothing to stop");
    }

    #[test]
    fn sharing_changes_the_headline() {
        assert_eq!(render(&view(Phase::Running { control: true, sharing: true })).headline, "Your screen is being shared");
        assert_eq!(render(&view(Phase::Running { control: true, sharing: false })).headline, "Ready");
    }

    #[test]
    fn a_note_is_appended() {
        let mut v = view(Phase::Running { control: false, sharing: false });
        v.note = "Shiksha is not reachable yet; retrying.".into();
        assert!(render(&v).body.ends_with("Shiksha is not reachable yet; retrying."));
    }

    #[test]
    fn pairing_failures_are_put_in_plain_words() {
        let real = r#"pairing did not complete: Create("Server { status: 401, code: \"device_proof_invalid\", detail: \"Invalid device proof\", retry_after_s: None }")"#;
        assert_eq!(pairing_failed(real), "Pairing did not finish. Shiksha refused it (device_proof_invalid). You can try again.");
        let offline = r#"pairing did not complete: Create("Http(NotSent(\"error sending request for url (http://127.0.0.1:8000/x)\"))")"#;
        assert!(pairing_failed(offline).contains("could not be reached"), "{}", pairing_failed(offline));
    }

    #[test]
    fn errors_are_put_in_plain_words() {
        assert!(friendly_error("credentials are no longer usable (Rejected); run with --pair").contains("open Shiksha Companion again to pair"));
        assert!(friendly_error("x is not the Shiksha collaboration API (it answered HTTP 404)").contains("wrong server"));
        assert!(friendly_error("boom").contains("boom"));
    }
}

// ── Win32 (x64 only) ──────────────────────────────────────────────────────

#[cfg(all(windows, target_pointer_width = "64"))]
pub use native::{another_instance_running, attach_parent_console, message_box, run_app_window};

#[cfg(all(windows, target_pointer_width = "64"))]
mod native {
    use super::*;
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::{Arc, Mutex};

    use crate::window::{scale, wide};

    #[repr(C)]
    #[derive(Copy, Clone, Default)]
    struct Rect {
        left: i32,
        top: i32,
        right: i32,
        bottom: i32,
    }

    #[repr(C)]
    struct Point {
        x: i32,
        y: i32,
    }

    #[repr(C)]
    struct Msg {
        hwnd: isize,
        message: u32,
        w_param: usize,
        l_param: isize,
        time: u32,
        pt: Point,
    }

    type WndProc = unsafe extern "system" fn(isize, u32, usize, isize) -> isize;

    #[repr(C)]
    struct WndClassExW {
        cb_size: u32,
        style: u32,
        lpfn_wnd_proc: WndProc,
        cb_cls_extra: i32,
        cb_wnd_extra: i32,
        h_instance: isize,
        h_icon: isize,
        h_cursor: isize,
        hbr_background: isize,
        lpsz_menu_name: *const u16,
        lpsz_class_name: *const u16,
        h_icon_sm: isize,
    }

    const _: () = assert!(std::mem::size_of::<Msg>() == 48);
    const _: () = assert!(std::mem::size_of::<WndClassExW>() == 80);

    #[link(name = "user32")]
    extern "system" {
        fn RegisterClassExW(c: *const WndClassExW) -> u16;
        #[allow(clippy::too_many_arguments)]
        fn CreateWindowExW(
            ex_style: u32,
            class: *const u16,
            title: *const u16,
            style: u32,
            x: i32,
            y: i32,
            w: i32,
            h: i32,
            parent: isize,
            menu: isize,
            instance: isize,
            param: *mut std::ffi::c_void,
        ) -> isize;
        fn DefWindowProcW(h: isize, msg: u32, w: usize, l: isize) -> isize;
        fn DestroyWindow(h: isize) -> i32;
        fn ShowWindow(h: isize, cmd: i32) -> i32;
        fn UpdateWindow(h: isize) -> i32;
        fn GetMessageW(msg: *mut Msg, h: isize, min: u32, max: u32) -> i32;
        fn TranslateMessage(msg: *const Msg) -> i32;
        fn DispatchMessageW(msg: *const Msg) -> isize;
        fn IsDialogMessageW(dlg: isize, msg: *mut Msg) -> i32;
        fn PostQuitMessage(code: i32);
        fn SendMessageW(h: isize, msg: u32, w: usize, l: isize) -> isize;
        fn SetWindowTextW(h: isize, text: *const u16) -> i32;
        fn EnableWindow(h: isize, enable: i32) -> i32;
        fn SetTimer(h: isize, id: usize, ms: u32, proc_: isize) -> usize;
        fn LoadCursorW(instance: isize, name: *const u16) -> isize;
        fn GetSystemMetrics(index: i32) -> i32;
        fn GetDpiForSystem() -> u32;
        fn AdjustWindowRectEx(r: *mut Rect, style: u32, menu: i32, ex_style: u32) -> i32;
        fn SetWindowLongPtrW(h: isize, index: i32, value: isize) -> isize;
        fn GetWindowLongPtrW(h: isize, index: i32) -> isize;
        fn MessageBoxW(h: isize, text: *const u16, caption: *const u16, kind: u32) -> i32;
    }

    #[link(name = "gdi32")]
    extern "system" {
        fn GetStockObject(index: i32) -> isize;
        fn SetBkMode(dc: isize, mode: i32) -> i32;
        #[allow(clippy::too_many_arguments)]
        fn CreateFontW(
            height: i32,
            width: i32,
            escapement: i32,
            orientation: i32,
            weight: i32,
            italic: u32,
            underline: u32,
            strikeout: u32,
            charset: u32,
            out_precision: u32,
            clip_precision: u32,
            quality: u32,
            pitch_family: u32,
            face: *const u16,
        ) -> isize;
    }

    #[link(name = "kernel32")]
    extern "system" {
        fn GetModuleHandleW(name: *const u16) -> isize;
        fn GetLastError() -> u32;
        fn CreateMutexW(attrs: *const std::ffi::c_void, initial_owner: i32, name: *const u16) -> isize;
        fn AttachConsole(pid: u32) -> i32;
        fn GetStdHandle(which: u32) -> isize;
    }

    const WM_DESTROY: u32 = 0x0002;
    const WM_CLOSE: u32 = 0x0010;
    const WM_COMMAND: u32 = 0x0111;
    const WM_TIMER: u32 = 0x0113;
    const WM_SETFONT: u32 = 0x0030;
    const WM_CTLCOLORSTATIC: u32 = 0x0138;
    const TRANSPARENT: i32 = 1;
    const WHITE_BRUSH: i32 = 0;

    const WS_OVERLAPPED_APP: u32 = 0x00C0_0000 /* CAPTION */ | 0x0008_0000 /* SYSMENU */ | 0x0002_0000 /* MINIMIZEBOX */;
    const WS_CHILD: u32 = 0x4000_0000;
    const WS_VISIBLE: u32 = 0x1000_0000;
    const WS_TABSTOP: u32 = 0x0001_0000;
    const BS_DEFPUSHBUTTON: u32 = 0x1;
    const BS_PUSHBUTTON: u32 = 0x0;
    const SS_CENTER: u32 = 0x1;
    const SS_NOPREFIX: u32 = 0x80;
    const SW_SHOW: i32 = 5;
    /// The first ShowWindow: honour how the program was started (normal, minimised, not
    /// activated), as Windows asks.
    const SW_SHOWDEFAULT: i32 = 10;
    /// A click on Pair is ignored this soon after the button appears. 🔴 Found 2026-12-10: a
    /// window that opens takes the keyboard, and keys typed for another program (Space,
    /// Enter) pressed the focused button and started pairing nine times.
    const PAIR_ARM_MS: u128 = 1000;
    const SW_HIDE: i32 = 0;
    const SM_CXSCREEN: i32 = 0;
    const SM_CYSCREEN: i32 = 1;
    const GWLP_USERDATA: i32 = -21;
    const COLOR_WINDOW_BRUSH: isize = 5 + 1;
    const IDC_ARROW: usize = 32512;
    const DEFAULT_GUI_FONT: i32 = 17;
    const ERROR_CLASS_ALREADY_EXISTS: u32 = 1410;
    const ERROR_ALREADY_EXISTS: u32 = 183;
    const MB_ICONINFORMATION: u32 = 0x40;
    const ATTACH_PARENT_PROCESS: u32 = u32::MAX;
    const STD_OUTPUT_HANDLE: u32 = -11i32 as u32;
    const FW_NORMAL: i32 = 400;
    const FW_SEMIBOLD: i32 = 600;
    const CLEARTYPE_QUALITY: u32 = 5;

    // Not 1 or 2: those are IDOK and IDCANCEL, which the dialog manager sends for Enter and
    // Esc. Esc must not quit the companion.
    const ID_PAIR: i32 = 101;
    const ID_QUIT: i32 = 102;
    const TIMER_ID: usize = 1;
    const TIMER_MS: u32 = 300;

    // 96-dpi layout.
    const W: i32 = 480;
    const H: i32 = 390;
    const M: i32 = 20;

    struct Win {
        view: Arc<Mutex<AppView>>,
        pair: Arc<AtomicBool>,
        headline: isize,
        body: isize,
        code: isize,
        pair_btn: isize,
        shown: Option<Display>,
        /// When the Pair button last became visible.
        pair_shown_at: Option<std::time::Instant>,
    }

    impl Win {
        fn refresh(&mut self) {
            let d = match self.view.lock() {
                Ok(v) => render(&v),
                Err(_) => return,
            };
            if self.shown.as_ref() == Some(&d) {
                return;
            }
            // SAFETY: the handles are this window's own children, alive while it is.
            unsafe {
                SetWindowTextW(self.headline, wide(&d.headline).as_ptr());
                SetWindowTextW(self.body, wide(&d.body.replace('\n', "\r\n")).as_ptr());
                SetWindowTextW(self.code, wide(&d.code).as_ptr());
                ShowWindow(self.code, if d.code.is_empty() { SW_HIDE } else { SW_SHOW });
                let was = self.shown.as_ref().map_or(false, |s| s.show_pair);
                if d.show_pair && !was {
                    self.pair_shown_at = Some(std::time::Instant::now());
                }
                ShowWindow(self.pair_btn, if d.show_pair { SW_SHOW } else { SW_HIDE });
                if d.show_pair && !self.pair.load(Ordering::SeqCst) {
                    EnableWindow(self.pair_btn, 1);
                }
            }
            self.shown = Some(d);
        }
    }

    unsafe extern "system" fn proc_(h: isize, msg: u32, w: usize, l: isize) -> isize {
        let win = GetWindowLongPtrW(h, GWLP_USERDATA) as *mut Win;
        match msg {
            WM_TIMER if !win.is_null() => {
                (*win).refresh();
                0
            }
            WM_COMMAND if !win.is_null() => {
                match (w & 0xFFFF) as i32 {
                    ID_PAIR => {
                        let armed = (*win).pair_shown_at.map_or(false, |t| t.elapsed().as_millis() >= PAIR_ARM_MS);
                        if armed {
                            (*win).pair.store(true, Ordering::SeqCst);
                            EnableWindow((*win).pair_btn, 0);
                        }
                    }
                    ID_QUIT => {
                        DestroyWindow(h);
                    }
                    _ => {}
                }
                0
            }
            // Labels on the window's own white, not the grey dialog face.
            WM_CTLCOLORSTATIC => {
                SetBkMode(w as isize, TRANSPARENT);
                GetStockObject(WHITE_BRUSH)
            }
            WM_CLOSE => {
                DestroyWindow(h);
                0
            }
            WM_DESTROY => {
                PostQuitMessage(0);
                0
            }
            _ => DefWindowProcW(h, msg, w, l),
        }
    }

    fn font(px: i32, weight: i32) -> isize {
        // SAFETY: plain GDI call with a valid NUL-terminated face name.
        unsafe { CreateFontW(-px, 0, 0, 0, weight, 0, 0, 0, 1, 0, 0, CLEARTYPE_QUALITY, 0, wide("Segoe UI").as_ptr()) }
    }

    #[allow(clippy::too_many_arguments)]
    fn child(parent: isize, class: &str, text: &str, style: u32, r: (i32, i32, i32, i32), id: i32, f: isize) -> isize {
        let (c, t) = (wide(class), wide(text));
        // SAFETY: valid strings; `id` is the child's HMENU.
        unsafe {
            let inst = GetModuleHandleW(std::ptr::null());
            let hw = CreateWindowExW(0, c.as_ptr(), t.as_ptr(), WS_CHILD | WS_VISIBLE | style, r.0, r.1, r.2, r.3, parent, id as isize, inst, std::ptr::null_mut());
            if hw != 0 {
                SendMessageW(hw, WM_SETFONT, f as usize, 1);
            }
            hw
        }
    }

    /// Open the window and run its message loop on this thread until it is closed.
    /// `pair` is set when the person clicks "Pair this computer".
    pub fn run_app_window(view: Arc<Mutex<AppView>>, pair: Arc<AtomicBool>) -> Result<(), String> {
        let class = wide("ShikshaCompanionApp");
        // SAFETY: Win32 window creation and message loop, all on this thread. `Win` is boxed
        // and outlives the window: it is freed only after the loop ends.
        unsafe {
            let inst = GetModuleHandleW(std::ptr::null());
            let wc = WndClassExW {
                cb_size: std::mem::size_of::<WndClassExW>() as u32,
                style: 0,
                lpfn_wnd_proc: proc_,
                cb_cls_extra: 0,
                cb_wnd_extra: 0,
                h_instance: inst,
                h_icon: 0,
                h_cursor: LoadCursorW(0, IDC_ARROW as *const u16),
                hbr_background: COLOR_WINDOW_BRUSH,
                lpsz_menu_name: std::ptr::null(),
                lpsz_class_name: class.as_ptr(),
                h_icon_sm: 0,
            };
            if RegisterClassExW(&wc) == 0 && GetLastError() != ERROR_CLASS_ALREADY_EXISTS {
                return Err("could not register the window class".into());
            }
            let dpi = GetDpiForSystem().max(96);
            let s = |px: i32| scale(px, dpi);
            let mut r = Rect { left: 0, top: 0, right: s(W), bottom: s(H) };
            AdjustWindowRectEx(&mut r, WS_OVERLAPPED_APP, 0, 0);
            let (ow, oh) = (r.right - r.left, r.bottom - r.top);
            let (x, y) = ((GetSystemMetrics(SM_CXSCREEN) - ow) / 2, (GetSystemMetrics(SM_CYSCREEN) - oh) / 2);
            let h = CreateWindowExW(0, class.as_ptr(), wide(TITLE).as_ptr(), WS_OVERLAPPED_APP, x, y, ow, oh, 0, 0, inst, std::ptr::null_mut());
            if h == 0 {
                return Err("could not create the window".into());
            }
            let (f_head, f_code) = (font(s(20), FW_SEMIBOLD), font(s(34), FW_SEMIBOLD));
            let mut f_body = font(s(15), FW_NORMAL);
            if f_body == 0 {
                f_body = GetStockObject(DEFAULT_GUI_FONT);
            }
            let headline = child(h, "STATIC", "", SS_NOPREFIX, (s(M), s(M), s(W - 2 * M), s(30)), 0, f_head);
            let body = child(h, "STATIC", "", SS_NOPREFIX, (s(M), s(M + 42), s(W - 2 * M), s(200)), 0, f_body);
            let code = child(h, "STATIC", "", SS_NOPREFIX | SS_CENTER, (s(M), s(M + 250), s(W - 2 * M), s(46)), 0, f_code);
            let pair_btn = child(h, "BUTTON", "Pair this computer", WS_TABSTOP | BS_DEFPUSHBUTTON, (s(M), s(H - M - 36), s(190), s(36)), ID_PAIR, f_body);
            child(h, "BUTTON", "Quit", WS_TABSTOP | BS_PUSHBUTTON, (s(W - M - 110), s(H - M - 36), s(110), s(36)), ID_QUIT, f_body);
            ShowWindow(code, SW_HIDE);
            ShowWindow(pair_btn, SW_HIDE);

            let win = Box::into_raw(Box::new(Win { view, pair, headline, body, code, pair_btn, shown: None, pair_shown_at: None }));
            SetWindowLongPtrW(h, GWLP_USERDATA, win as isize);
            (*win).refresh();
            SetTimer(h, TIMER_ID, TIMER_MS, 0);
            ShowWindow(h, SW_SHOWDEFAULT);
            UpdateWindow(h);

            let mut msg = std::mem::zeroed::<Msg>();
            while GetMessageW(&mut msg, 0, 0, 0) > 0 {
                if IsDialogMessageW(h, &mut msg) == 0 {
                    TranslateMessage(&msg);
                    DispatchMessageW(&msg);
                }
            }
            SetWindowLongPtrW(h, GWLP_USERDATA, 0);
            drop(Box::from_raw(win));
        }
        Ok(())
    }

    /// True if another Shiksha Companion is already running for this user. Holds the
    /// named mutex for the life of the process when it is the first.
    pub fn another_instance_running() -> bool {
        // SAFETY: plain Win32 call; the handle is deliberately never closed.
        unsafe {
            let h = CreateMutexW(std::ptr::null(), 0, wide("Local\\ShikshaCompanion").as_ptr());
            h != 0 && GetLastError() == ERROR_ALREADY_EXISTS
        }
    }

    pub fn message_box(text: &str) {
        // SAFETY: plain Win32 call with valid strings.
        unsafe {
            MessageBoxW(0, wide(text).as_ptr(), wide(TITLE).as_ptr(), MB_ICONINFORMATION);
        }
    }

    /// A windowed (GUI-subsystem) program has no console. Started from a terminal with
    /// arguments, borrow the terminal's console so its output still appears there. When
    /// output is already redirected (a pipe or file, as the e2e scripts do), leave it alone.
    pub fn attach_parent_console() {
        // SAFETY: plain Win32 calls.
        unsafe {
            if GetStdHandle(STD_OUTPUT_HANDLE) == 0 {
                AttachConsole(ATTACH_PARENT_PROCESS);
            }
        }
    }
}
