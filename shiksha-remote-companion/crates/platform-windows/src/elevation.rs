//! Is a window in front that this process cannot send input to?
//!
//! Windows blocks input injection into a window of a **higher integrity level** (UIPI): an
//! ordinary process's `SendInput` into an administrator window is silently dropped, with no
//! error. A controller would see the pointer move and nothing happen, and nobody would know
//! why. So the companion looks at what is in front and, if it is an elevated window it cannot
//! reach, says so on the always-visible indicator.
//!
//! The decision is a pure function over what could be learned ([`classify`]) so it is tested;
//! the Win32 calls that learn it are a thin shell on top and are checked on real hardware only
//! for the "not elevated" side (a positive needs an administrator window).
//!
//! Not a security control: this only *reports*. Whether input lands is up to Windows.

/// What was learned about the foreground window's process.
#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub enum Target {
    /// No foreground window (the desktop, or a transition).
    NoWindow,
    /// The foreground window is this process's own.
    Ours,
    /// The process could not be opened or its token read: usually a higher integrity level
    /// (or a protected process). Either way our input is unlikely to land there.
    Inaccessible,
    /// Its token was read; `true` if it is elevated.
    Elevated(bool),
}

#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub enum Front {
    /// Input can reach the window in front.
    Reachable,
    /// An elevated window is in front and this process is not elevated: injection is dropped.
    ElevatedAbove,
    /// Could not tell.
    Unknown,
}

/// Pure: what to report. If *we* are elevated we can reach everything but the secure desktop
/// (which the adapter already reports as blocked), so there is nothing to warn about.
pub fn classify(own_elevated: bool, target: Target) -> Front {
    if own_elevated {
        return Front::Reachable;
    }
    match target {
        Target::NoWindow => Front::Unknown,
        Target::Ours | Target::Elevated(false) => Front::Reachable,
        Target::Elevated(true) | Target::Inaccessible => Front::ElevatedAbove,
    }
}

#[cfg(windows)]
pub use win::front_window;

#[cfg(windows)]
mod win {
    use super::{classify, Front, Target};

    const PROCESS_QUERY_LIMITED_INFORMATION: u32 = 0x1000;
    const TOKEN_QUERY: u32 = 0x0008;
    const TOKEN_ELEVATION_CLASS: u32 = 20; // TOKEN_INFORMATION_CLASS::TokenElevation

    #[repr(C)]
    struct TokenElevation {
        token_is_elevated: u32,
    }

    const _: () = assert!(std::mem::size_of::<TokenElevation>() == 4);

    #[link(name = "user32")]
    extern "system" {
        fn GetForegroundWindow() -> isize;
        fn GetWindowThreadProcessId(hwnd: isize, pid: *mut u32) -> u32;
    }

    #[link(name = "kernel32")]
    extern "system" {
        fn OpenProcess(access: u32, inherit: i32, pid: u32) -> isize;
        fn GetCurrentProcess() -> isize;
        fn GetCurrentProcessId() -> u32;
        fn CloseHandle(h: isize) -> i32;
    }

    #[link(name = "advapi32")]
    extern "system" {
        fn OpenProcessToken(process: isize, access: u32, token: *mut isize) -> i32;
        fn GetTokenInformation(token: isize, class: u32, info: *mut std::ffi::c_void, len: u32, ret: *mut u32) -> i32;
    }

    /// Is the token of `process` elevated? `None` if it could not be read.
    fn elevated(process: isize) -> Option<bool> {
        let mut token = 0isize;
        // SAFETY: valid out-pointer; the handle is closed below.
        unsafe {
            if OpenProcessToken(process, TOKEN_QUERY, &mut token) == 0 {
                return None;
            }
            let mut info = TokenElevation { token_is_elevated: 0 };
            let mut ret = 0u32;
            let ok = GetTokenInformation(
                token,
                TOKEN_ELEVATION_CLASS,
                &mut info as *mut TokenElevation as *mut std::ffi::c_void,
                std::mem::size_of::<TokenElevation>() as u32,
                &mut ret,
            );
            CloseHandle(token);
            (ok != 0).then_some(info.token_is_elevated != 0)
        }
    }

    /// What is in front right now, as far as injection is concerned.
    pub fn front_window() -> Front {
        // SAFETY: plain value-in/value-out Win32 calls; every handle opened is closed.
        unsafe {
            let own_elevated = elevated(GetCurrentProcess()).unwrap_or(false);
            let hwnd = GetForegroundWindow();
            if hwnd == 0 {
                return classify(own_elevated, Target::NoWindow);
            }
            let mut pid = 0u32;
            GetWindowThreadProcessId(hwnd, &mut pid);
            if pid == 0 {
                return classify(own_elevated, Target::NoWindow);
            }
            if pid == GetCurrentProcessId() {
                return classify(own_elevated, Target::Ours);
            }
            let process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid);
            if process == 0 {
                return classify(own_elevated, Target::Inaccessible);
            }
            let target = match elevated(process) {
                Some(e) => Target::Elevated(e),
                None => Target::Inaccessible,
            };
            CloseHandle(process);
            classify(own_elevated, target)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_elevated_window_over_a_normal_process_is_reported() {
        assert_eq!(classify(false, Target::Elevated(true)), Front::ElevatedAbove);
    }

    #[test]
    fn an_inaccessible_window_is_assumed_out_of_reach() {
        assert_eq!(classify(false, Target::Inaccessible), Front::ElevatedAbove);
    }

    #[test]
    fn ordinary_windows_and_our_own_are_reachable() {
        assert_eq!(classify(false, Target::Elevated(false)), Front::Reachable);
        assert_eq!(classify(false, Target::Ours), Front::Reachable);
    }

    #[test]
    fn no_foreground_window_is_unknown_not_reachable() {
        assert_eq!(classify(false, Target::NoWindow), Front::Unknown);
    }

    #[test]
    fn an_elevated_companion_has_nothing_to_warn_about() {
        for t in [Target::NoWindow, Target::Ours, Target::Inaccessible, Target::Elevated(true), Target::Elevated(false)] {
            assert_eq!(classify(true, t), Front::Reachable, "{t:?}");
        }
    }
}
