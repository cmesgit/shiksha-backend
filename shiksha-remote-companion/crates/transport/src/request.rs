//! From a grant the server says is approved to something the owner can be asked about.
//!
//! This decides nothing about consent: `core::consent::ConsentDialog` does. It only
//! refuses to *ask* when the grant is not in a state worth asking about, and it builds
//! the prompt from the server's record so the dialog can never show a name the
//! controller chose.

use shiksha_companion_core::consent::{ControlPrompt, RecordingStatus};

use crate::device_api::GrantView;

/// What the companion knows locally. The server does not send these today.
pub struct Context {
    pub meeting_title: String,
    pub display_label: String,
    /// The chord that is actually registered.
    pub stop_shortcut: String,
    /// The capture generation the companion is publishing right now.
    pub local_capture_generation: u64,
}

#[derive(Debug, PartialEq, Eq)]
pub enum NotReady {
    /// Anything but `approved` (or `paused`, for a resume): `requested` is not the owner's
    /// yes, and `active` and the rest are not for activating.
    NotApproved(String),
    /// A paused grant this companion is not holding (it restarted, or the hold lapsed). A
    /// resume is only ever offered for a pause the companion itself saw.
    NotHeld,
    NoConsentNonce,
    /// The server recorded a capture generation and it is not the one being published.
    /// (An approved grant has none yet: the companion supplies it at activation.)
    CaptureChanged { server: u64, local: u64 },
    NoCapabilities,
    /// The server says the room is being recorded. Refused: a recording outlives the grant
    /// (OD-03's reasoning, applied to the known-on case too; proposal decision D1).
    RecordingOn,
    /// The server says the room has an audience beyond its participants (OD-03).
    Broadcast,
}

pub struct Ready {
    /// True for a paused grant whose owner asked to resume: activation then goes to
    /// `/resume/`, and the caller must first check that the core is holding this grant.
    pub resume: bool,
    pub grant_id: String,
    pub version: u64,
    pub consent_nonce: String,
    pub capture_generation: u64,
    pub prompt: ControlPrompt,
}

/// A resume is only ever offered for a pause this companion itself saw and is still holding.
/// Anything else (a restart, a lapsed hold, another grant) is refused before any dialog: the
/// server saying "paused, with an intent" is not, on its own, a reason to ask the owner.
/// `held` is the core's `held_grant()`.
pub fn require_held_for_resume(ready: &Ready, held: Option<&str>) -> Result<(), NotReady> {
    if ready.resume && held != Some(ready.grant_id.as_str()) {
        return Err(NotReady::NotHeld);
    }
    Ok(())
}

pub fn ready_from(g: &GrantView, ctx: Context) -> Result<Ready, NotReady> {
    let resume = match g.state.as_str() {
        "approved" => false,
        "paused" => true,
        _ => return Err(NotReady::NotApproved(g.state.clone())),
    };
    let nonce = match g.consent_nonce.as_deref() {
        Some(n) if !n.is_empty() => n.to_string(),
        _ => return Err(NotReady::NoConsentNonce),
    };
    // 🔴 An approved grant has `capture_generation: null`: the server learns it from the
    // companion's activate request. Requiring it here refused every real request (found by
    // parsing real server output). If the server *did* record one, it must match ours.
    if let Some(server) = g.capture_generation {
        if server != ctx.local_capture_generation {
            return Err(NotReady::CaptureChanged { server, local: ctx.local_capture_generation });
        }
    }
    if g.capabilities.is_empty() {
        return Err(NotReady::NoCapabilities);
    }
    // The server's statement, read fail-closed: absent, malformed or unrecognised is
    // unknown, and an unknown policy makes the dialog refuse to open (OD-03).
    let (recording, broadcast) = match &g.policy {
        Some(p) => (
            match p.recording.as_str() {
                "off" => RecordingStatus::Known { recording: false },
                "on" => return Err(NotReady::RecordingOn),
                _ => RecordingStatus::Unknown,
            },
            p.broadcast,
        ),
        None => (RecordingStatus::Unknown, false),
    };
    if broadcast {
        return Err(NotReady::Broadcast);
    }
    Ok(Ready {
        resume,
        grant_id: g.id.clone(),
        version: g.version,
        consent_nonce: nonce,
        capture_generation: ctx.local_capture_generation,
        prompt: ControlPrompt {
            controller_name: g.controller_name.clone(),
            controller_context: String::new(),
            meeting_title: ctx.meeting_title,
            device_name: g.device_name.clone(),
            display_label: ctx.display_label,
            // Exactly what the owner approved in the browser. Never widened here.
            capabilities: g.capabilities.clone(),
            stop_shortcut: ctx.stop_shortcut,
            recording,
            public_broadcast: broadcast,
        },
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::device_api::GrantPolicy;
    use shiksha_companion_core::clock::Mono;
    use shiksha_companion_core::consent::{ConsentDialog, OpenRefusal};

    fn grant() -> GrantView {
        GrantView {
            id: "g1".into(),
            version: 4,
            state: "approved".into(),
            reason: None,
            controller_name: "Asha Rao".into(),
            device_name: "Front desk PC".into(),
            capabilities: vec!["pointer.move".into(), "keyboard.physical".into()],
            request_expires_at: None,
            capture_generation: Some(7),
            consent_nonce: Some("nonce".into()),
            policy: Some(policy("off", false)),
        }
    }

    fn policy(recording: &str, broadcast: bool) -> GrantPolicy {
        GrantPolicy { recording: recording.into(), broadcast }
    }

    fn ctx() -> Context {
        Context {
            meeting_title: "Maths".into(),
            display_label: "Display 1".into(),
            stop_shortcut: "Ctrl+Alt+Shift+F12".into(),
            local_capture_generation: 7,
        }
    }

    #[test]
    fn an_approved_grant_becomes_a_prompt_from_the_servers_own_record() {
        let r = ready_from(&grant(), ctx()).ok().unwrap();
        assert_eq!(r.prompt.controller_name, "Asha Rao");
        assert_eq!(r.prompt.device_name, "Front desk PC");
        assert_eq!((r.grant_id.as_str(), r.version, r.capture_generation), ("g1", 4, 7));
    }

    #[test]
    fn capabilities_are_exactly_what_the_server_says_was_approved() {
        let r = ready_from(&grant(), ctx()).ok().unwrap();
        assert_eq!(r.prompt.capabilities, ["pointer.move", "keyboard.physical"]);
    }

    #[test]
    fn only_approved_or_a_paused_resume_is_worth_asking_about() {
        // `paused` is deliberately absent: it is a resume, covered by its own tests, and the
        // caller additionally requires that the core is holding that exact pause.
        for st in ["requested", "active", "declined", "revoked", "expired", "completed", "failed", ""] {
            let mut g = grant();
            g.state = st.into();
            assert_eq!(
                ready_from(&g, ctx()).err(),
                Some(NotReady::NotApproved(st.into())),
                "{st}"
            );
        }
    }

    #[test]
    fn a_missing_or_empty_consent_nonce_is_not_ready() {
        let mut g = grant();
        g.consent_nonce = None;
        assert_eq!(ready_from(&g, ctx()).err(), Some(NotReady::NoConsentNonce));
        g.consent_nonce = Some(String::new());
        assert_eq!(ready_from(&g, ctx()).err(), Some(NotReady::NoConsentNonce));
    }

    #[test]
    fn a_grant_for_a_different_capture_is_not_ready() {
        let mut g = grant();
        g.capture_generation = Some(6);
        assert_eq!(
            ready_from(&g, ctx()).err(),
            Some(NotReady::CaptureChanged { server: 6, local: 7 })
        );
        // None is normal for an approved grant: the companion supplies it at activation.
        g.capture_generation = None;
        let r = ready_from(&g, ctx()).ok().unwrap();
        assert_eq!(r.capture_generation, 7, "the local generation is what gets activated with");
    }

    #[test]
    fn no_capabilities_is_not_ready() {
        let mut g = grant();
        g.capabilities.clear();
        assert_eq!(ready_from(&g, ctx()).err(), Some(NotReady::NoCapabilities));
    }

    #[test]
    fn no_policy_from_the_server_means_unknown_and_the_dialog_will_not_open() {
        let mut g = grant();
        g.policy = None;
        let r = ready_from(&g, ctx()).ok().unwrap();
        assert_eq!(ConsentDialog::open(Mono(0), r.prompt, false).err(), Some(OpenRefusal::PolicyUnknown));
    }

    #[test]
    fn an_unrecognised_recording_value_is_unknown_not_off() {
        for v in ["", "maybe", "OFF", "false", "0"] {
            let mut g = grant();
            g.policy = Some(policy(v, false));
            let r = ready_from(&g, ctx()).ok().unwrap();
            assert_eq!(r.prompt.recording, RecordingStatus::Unknown, "{v:?}");
            assert_eq!(ConsentDialog::open(Mono(0), r.prompt, false).err(), Some(OpenRefusal::PolicyUnknown));
        }
    }

    #[test]
    fn recording_off_and_no_audience_opens_the_dialog() {
        let r = ready_from(&grant(), ctx()).ok().unwrap();
        assert_eq!(r.prompt.recording, RecordingStatus::Known { recording: false });
        assert!(ConsentDialog::open(Mono(0), r.prompt, false).is_ok());
    }

    #[test]
    fn recording_on_is_refused_before_any_dialog() {
        let mut g = grant();
        g.policy = Some(policy("on", false));
        assert_eq!(ready_from(&g, ctx()).err(), Some(NotReady::RecordingOn));
    }

    #[test]
    fn a_broadcast_is_refused_even_when_recording_is_off() {
        let mut g = grant();
        g.policy = Some(policy("off", true));
        assert_eq!(ready_from(&g, ctx()).err(), Some(NotReady::Broadcast));
    }

    #[test]
    fn a_resume_needs_a_pause_this_companion_is_holding() {
        let mut g = grant();
        g.state = "paused".into();
        let resume = ready_from(&g, ctx()).ok().unwrap();
        assert_eq!(require_held_for_resume(&resume, None), Err(NotReady::NotHeld));
        assert_eq!(require_held_for_resume(&resume, Some("another")), Err(NotReady::NotHeld));
        assert_eq!(require_held_for_resume(&resume, Some("g1")), Ok(()));
        // A first approval is not a resume, so it never needs a hold.
        let first = ready_from(&grant(), ctx()).ok().unwrap();
        assert_eq!(require_held_for_resume(&first, None), Ok(()));
    }

    #[test]
    fn an_approved_grant_is_not_a_resume_and_a_paused_one_is() {
        assert!(!ready_from(&grant(), ctx()).ok().unwrap().resume);
        let mut g = grant();
        g.state = "paused".into();
        assert!(ready_from(&g, ctx()).ok().unwrap().resume);
    }

    #[test]
    fn a_paused_grant_still_needs_its_nonce_and_a_matching_capture() {
        let mut g = grant();
        g.state = "paused".into();
        g.consent_nonce = None; // the server withholds it without a live resume intent
        assert_eq!(ready_from(&g, ctx()).err(), Some(NotReady::NoConsentNonce));
        let mut g = grant();
        g.state = "paused".into();
        g.capture_generation = Some(8); // the capture moved while paused
        assert_eq!(
            ready_from(&g, ctx()).err(),
            Some(NotReady::CaptureChanged { server: 8, local: 7 })
        );
    }

    #[test]
    fn a_paused_grant_is_still_refused_when_recording_or_broadcast() {
        let mut g = grant();
        g.state = "paused".into();
        g.policy = Some(policy("on", false));
        assert_eq!(ready_from(&g, ctx()).err(), Some(NotReady::RecordingOn));
    }

    #[test]
    fn every_other_state_is_still_not_for_activating() {
        for st in ["requested", "active", "revoked", "failed", "expired", "declined", "completed"] {
            let mut g = grant();
            g.state = st.into();
            assert_eq!(ready_from(&g, ctx()).err(), Some(NotReady::NotApproved(st.into())), "{st}");
        }
    }
}
