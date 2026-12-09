//! The things that must surround a grant, built in the only order that is safe.
//!
//! Nothing here decides anything: the rules are in `core` (`ConsentDialog`,
//! `Companion`). This module owns the *lifetimes* so the app cannot get the order
//! wrong:
//!
//! 1. [`GrantKit::new`] registers the physical Stop chord. If that fails there is
//!    no kit, hence no way to ask for consent: no Stop, no control.
//! 2. [`GrantKit::ask`] starts the input monitor *before* the dialog opens (the
//!    dialog judges "was that click physical?" from it), shows the dialog, and on
//!    Allow opens the always-visible status window **before returning**. So by the
//!    time the caller can activate anything, the indicator, the chord and the
//!    monitor all exist, and there is no activation path without them.
//! 3. The caller activates, then [`GrantGuard::arm`]s, then calls
//!    [`GrantGuard::poll`] often and feeds each event to [`apply`].
//! 4. Dropping the guard removes the indicator and the monitor.
//!
//! 🔴 Not run: no window has ever been drawn and no hook installed. The pure part
//! (`events`, `apply`) has tests that have compiled but not run.

use crate::watchdog::HelperHealth;
use shiksha_companion_core::adapter::InputAdapter;
use shiksha_companion_core::clock::{Entropy, MonotonicClock};
use shiksha_companion_core::companion::{Companion, Outbound, TransportEvent};

/// What the guard noticed since the last poll.
#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub enum GuardEvent {
    /// The Stop chord was pressed. The latch is already closed.
    StopChord,
    /// The Stop button on the status window was pressed. The latch is already closed.
    StopButton,
    /// The owner used the keyboard or mouse themselves.
    PhysicalActivity,
}

#[derive(Copy, Clone, Debug, Default, PartialEq, Eq)]
pub struct Signals {
    pub chord: bool,
    pub button: bool,
    pub activity: bool,
}

/// Turn raw signals into events. Stops come **first**: pressing the Stop button or
/// the chord is itself physical input, and the grant should record that the owner
/// stopped it, not merely that they touched the machine.
pub fn events(s: Signals) -> Vec<GuardEvent> {
    let mut v = Vec::new();
    if s.chord {
        v.push(GuardEvent::StopChord);
    }
    if s.button {
        v.push(GuardEvent::StopButton);
    }
    if s.activity {
        v.push(GuardEvent::PhysicalActivity);
    }
    v
}

/// Feed an event to the companion and return what it wants sent. Every event ends
/// authority; none can widen it. Idempotent in the companion, so a stop followed
/// by activity is safe.
pub fn apply<A: InputAdapter, C: MonotonicClock, E: Entropy>(
    companion: &mut Companion<A, C, E>,
    ev: GuardEvent,
) -> Vec<Outbound> {
    match ev {
        GuardEvent::StopChord | GuardEvent::StopButton => companion.sync_after_latch_stop(),
        GuardEvent::PhysicalActivity => companion.on_transport(TransportEvent::PhysicalActivity),
    }
}

/// Poll this with the guard. If the cleanup helper has died, end the grant now: that
/// releases every tracked key and button through the adapter while the app is still
/// alive to do it. Without this, a held key outlives the helper and, if the app then
/// dies too, nothing ever releases it (found on hardware, 2026-11-30).
pub fn supervise<A: InputAdapter + HelperHealth, C: MonotonicClock, E: Entropy>(
    companion: &mut Companion<A, C, E>,
) -> Vec<Outbound> {
    if companion.adapter_mut().helper_lost() {
        companion.local_stop()
    } else {
        Vec::new()
    }
}

#[cfg(all(windows, target_pointer_width = "64"))]
pub use native::{confirm_physical, Approved, AskError, GrantGuard, GrantKit, ShareGuard};

#[cfg(all(windows, target_pointer_width = "64"))]
mod native {
    use super::*;
    use crate::emergency::{EmergencyStop, HotkeyError};
    use crate::provenance::{MonitorError, PhysicalMonitor, PhysicalState};
    use crate::window::{run_consent, status_text, StatusWindow, WindowError};
    use shiksha_companion_core::companion::StopLatch;
    use shiksha_companion_core::consent::{
        ConsentDialog, ControlPrompt, Decision, OpenRefusal, Outcome,
    };
    use std::sync::Arc;

    // ── Sounds: control begins, control ends ──
    //
    // The indicator never takes focus, so a screen reader does not announce it (tried and
    // recorded in WINDOWS_TODO 1.5). A sound reaches everyone without focus: the owner's own
    // "device connected / disconnected" sounds, from their sound scheme, so they are familiar,
    // follow the system volume and are silent if the owner has turned sounds off.

    #[link(name = "winmm")]
    extern "system" {
        fn PlaySoundW(sound: *const u16, module: isize, flags: u32) -> i32;
    }
    const SND_ASYNC: u32 = 0x0001;
    const SND_NODEFAULT: u32 = 0x0002;
    const SND_ALIAS: u32 = 0x0001_0000;

    fn play_system_sound(alias: &str) {
        let w: Vec<u16> = alias.encode_utf16().chain(std::iter::once(0)).collect();
        // SAFETY: a NUL-terminated alias; asynchronous, so this never blocks the caller.
        unsafe {
            PlaySoundW(w.as_ptr(), 0, SND_ALIAS | SND_ASYNC | SND_NODEFAULT);
        }
    }

    #[derive(Debug, PartialEq, Eq)]
    pub enum AskError {
        /// The dialog refused to open (policy unknown, public broadcast, grant live…).
        Refused(OpenRefusal),
        /// Without the input monitor Allow cannot be told from an injected click.
        Monitor(MonitorError),
        Window(WindowError),
        /// The owner said no, or the dialog timed out. Nothing was activated.
        Declined { outcome: Outcome, refused_approvals: u32 },
        /// Allowed, but the indicator could not be shown, so nothing may activate.
        NoIndicator(WindowError),
    }

    /// A one-off native confirmation that only a real person can answer, with the same rules
    /// as every other consent dialog (Deny by default, a dwell before Allow, physical input
    /// only, deny on timeout). For pairing, where there is no chord or latch yet.
    ///
    /// `Ok(())` only for a physical Allow. Anything else, including a failure to show the
    /// dialog or to start the input monitor, is an `Err`: the answer is "no".
    pub fn confirm_physical<C: MonotonicClock + Copy + 'static>(
        clock: C,
        physical: Arc<PhysicalState>,
        title: String,
        lines: Vec<String>,
    ) -> Result<(), AskError> {
        let monitor = PhysicalMonitor::start_with(physical).map_err(AskError::Monitor)?;
        let dialog = ConsentDialog::open_confirmation(clock.now(), title, lines, false).map_err(AskError::Refused)?;
        let res = run_consent(dialog, clock, monitor.state()).map_err(AskError::Window)?;
        if res.outcome == Outcome::Allowed {
            Ok(())
        } else {
            Err(AskError::Declined { outcome: res.outcome, refused_approvals: res.refused_approvals })
        }
    }

    /// Owns the Stop chord for as long as sharing can be controlled.
    pub struct GrantKit {
        latch: Arc<StopLatch>,
        chord: Arc<EmergencyStop>,
        physical: Arc<PhysicalState>,
    }

    pub struct Approved {
        pub decision: Decision,
        /// Allow attempts refused for being injected or early. Worth reporting.
        pub refused_approvals: u32,
        pub guard: GrantGuard,
    }

    impl GrantKit {
        /// `physical` must be the same state the input adapter reads held
        /// modifiers from. `Err` means there is no effective emergency Stop: do not
        /// offer control, and leave `Companion::set_emergency_stop_ready(false)`.
        pub fn new(latch: Arc<StopLatch>, physical: Arc<PhysicalState>) -> Result<Self, HotkeyError> {
            let chord = EmergencyStop::register_default(latch.clone())?;
            Ok(Self { latch, chord: Arc::new(chord), physical })
        }

        /// The chord, as the owner is told it.
        pub fn stop_shortcut(&self) -> String {
            self.chord.shortcut_text()
        }

        /// Is the Stop chord still registered and being listened for? See
        /// [`EmergencyStop::is_alive`].
        pub fn chord_alive(&self) -> bool {
            self.chord.is_alive()
        }

        /// Has the chord fired while no grant was active? The latch is already closed.
        pub fn take_chord_idle(&self) -> bool {
            self.chord.take_fired()
        }

        /// Ask the owner to confirm **sharing** their screen. Same dialog rules as control
        /// (Deny by default, a dwell before Allow, physical input only, deny on timeout), and
        /// on Allow the always-visible indicator opens before this returns. Sharing is not
        /// consent to control: nothing here activates a grant.
        pub fn confirm_share<C: MonotonicClock + Copy + 'static>(
            &self,
            clock: C,
            title: String,
            lines: Vec<String>,
            grant_active: bool,
        ) -> Result<ShareGuard, AskError> {
            let monitor = PhysicalMonitor::start_with(self.physical.clone()).map_err(AskError::Monitor)?;
            let dialog =
                ConsentDialog::open_confirmation(clock.now(), title, lines, grant_active).map_err(AskError::Refused)?;
            let res = run_consent(dialog, clock, monitor.state()).map_err(AskError::Window)?;
            if res.outcome != Outcome::Allowed {
                return Err(AskError::Declined { outcome: res.outcome, refused_approvals: res.refused_approvals });
            }
            let text = format!("Sharing your screen\nStop: {} or this button", self.chord.shortcut_text());
            let status = StatusWindow::open(self.latch.clone(), text.clone()).map_err(AskError::NoIndicator)?;
            let generation_at_start = self.latch.owner_generation();
            Ok(ShareGuard { status, base_text: text, latch: self.latch.clone(), generation_at_start })
        }

        /// Ask the owner. Blocks until decided; call on a thread that may own a
        /// window. `grant_active` must be true if any grant can inject right now
        /// (the dialog then refuses to open).
        ///
        /// The prompt's `stop_shortcut` is overwritten with the real chord so the
        /// dialog can never promise a key that is not registered.
        pub fn ask<C: MonotonicClock + Copy + 'static>(
            &self,
            clock: C,
            mut prompt: ControlPrompt,
            grant_active: bool,
        ) -> Result<Approved, AskError> {
            prompt.stop_shortcut = self.chord.shortcut_text();
            let name = prompt.controller_name.clone();
            let shortcut = prompt.stop_shortcut.clone();

            let monitor = PhysicalMonitor::start_with(self.physical.clone()).map_err(AskError::Monitor)?;
            let dialog = ConsentDialog::open(clock.now(), prompt, grant_active).map_err(AskError::Refused)?;
            let res = run_consent(dialog, clock, monitor.state()).map_err(AskError::Window)?;

            let decision = match (res.outcome, res.decision) {
                (Outcome::Allowed, Some(d)) => d,
                (o, _) => return Err(AskError::Declined { outcome: o, refused_approvals: res.refused_approvals }),
            };

            // The indicator comes before any authority exists.
            let status = StatusWindow::open(self.latch.clone(), status_text(&name, &shortcut))
                .map_err(AskError::NoIndicator)?;
            play_system_sound("DeviceConnect");

            Ok(Approved {
                decision,
                refused_approvals: res.refused_approvals,
                guard: GrantGuard { status, base_text: status_text(&name, &shortcut), monitor, chord: self.chord.clone(), physical: self.physical.clone() },
            })
        }
    }

    impl Drop for GrantGuard {
        /// Control has ended (however it ended): say so out loud.
        fn drop(&mut self) {
            play_system_sound("DeviceDisconnect");
        }
    }

    /// Alive while the screen is shared. Dropping it removes the indicator.
    ///
    /// Stopping is read from the lock-free latch, not from a flag: the Stop chord and
    /// the status window's Stop button both close the latch first, and the app's idle
    /// chord poller may consume the chord's own flag before this sees it.
    pub struct ShareGuard {
        status: StatusWindow,
        /// What the indicator says normally, so a notice can be added and then undone.
        base_text: String,
        latch: Arc<StopLatch>,
        generation_at_start: u64,
    }

    impl ShareGuard {
        /// Has the owner pressed Stop (chord or button) since sharing began?
        pub fn stop_requested(&self) -> bool {
            self.latch.owner_generation() != self.generation_at_start
        }

        pub fn set_text(&self, t: String) {
            self.status.set_text(t);
        }

        /// The normal text with a notice line added.
        pub fn notice(&self, line: &str) {
            self.status.set_text(format!("{}\r\n{line}", self.base_text));
        }

        /// Put the normal indicator text back.
        pub fn restore_text(&self) {
            self.status.set_text(self.base_text.clone());
        }
    }

    /// Alive from Allow until the grant ends. Drop it to remove the indicator and
    /// the monitor.
    pub struct GrantGuard {
        status: StatusWindow,
        /// What the indicator says normally, so a warning can be replaced and then undone.
        base_text: String,
        // Declared after `status` so the indicator goes first, the monitor last.
        monitor: PhysicalMonitor,
        chord: Arc<EmergencyStop>,
        physical: Arc<PhysicalState>,
    }

    impl GrantGuard {
        /// Call once, right after activation succeeds. The owner's own clicks while
        /// answering the dialog, and anything they did during the activation
        /// request, happened before any input could be injected, so they must not
        /// end the grant that was just approved.
        pub fn arm(&self) {
            let _ = self.physical.take_activity();
        }

        /// Poll often (the watchdog tick is a good place).
        pub fn poll(&self) -> Vec<GuardEvent> {
            events(Signals {
                chord: self.chord.take_fired(),
                button: self.status.take_stop_pressed(),
                activity: self.physical.take_activity(),
            })
        }

        pub fn set_status_text(&self, t: String) {
            self.status.set_text(t);
        }

        /// Put the normal indicator text back after a warning.
        pub fn restore_status_text(&self) {
            self.status.set_text(self.base_text.clone());
        }

        /// The normal text with a warning line added: the owner and anyone watching see it.
        pub fn warn_status_text(&self, warning: &str) {
            self.status.set_text(format!("{}\r\n{warning}", self.base_text));
        }

        pub fn monitor_state(&self) -> Arc<PhysicalState> {
            self.monitor.state()
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use shiksha_companion_core::adapter::FakeInputAdapter;
    use shiksha_companion_core::clock::{CountingEntropy, FakeClock};
    use shiksha_companion_core::companion::{DeviceIdentity, StopLatch};

    #[test]
    fn nothing_noticed_means_no_events() {
        assert!(events(Signals::default()).is_empty());
    }

    #[test]
    fn stops_come_before_activity() {
        let v = events(Signals { chord: true, button: true, activity: true });
        assert_eq!(v, vec![GuardEvent::StopChord, GuardEvent::StopButton, GuardEvent::PhysicalActivity]);
    }

    #[test]
    fn activity_alone_is_reported() {
        assert_eq!(events(Signals { activity: true, ..Default::default() }), vec![GuardEvent::PhysicalActivity]);
    }

    #[test]
    fn events_on_an_idle_companion_change_nothing() {
        let mut c = Companion::new(
            FakeInputAdapter::default(),
            FakeClock::new(),
            CountingEntropy::default(),
            StopLatch::new(),
            DeviceIdentity { device_id: String::new(), key_thumbprint: String::new() },
        );
        for ev in [GuardEvent::StopChord, GuardEvent::StopButton, GuardEvent::PhysicalActivity] {
            assert!(apply(&mut c, ev).is_empty(), "{ev:?} sent something with no grant");
        }
    }
}
