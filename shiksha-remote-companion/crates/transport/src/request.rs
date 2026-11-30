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
    /// 🔴 The grant carries no recording or broadcast indicator (see HANDOFF). Until the
    /// contract adds one the caller can only say `Unknown`, and the dialog then refuses
    /// to open, as the spec requires ("refuse MVP activation if policy unknown").
    pub recording: RecordingStatus,
    pub public_broadcast: bool,
    /// The chord that is actually registered.
    pub stop_shortcut: String,
    /// The capture generation the companion is publishing right now.
    pub local_capture_generation: u64,
}

#[derive(Debug, PartialEq, Eq)]
pub enum NotReady {
    /// Anything but `approved`: `requested` is not the owner's yes, and `active` and
    /// the rest are not for activating.
    NotApproved(String),
    NoConsentNonce,
    NoCaptureGeneration,
    /// The grant was made for a capture that is not the one being published.
    CaptureChanged { server: u64, local: u64 },
    NoCapabilities,
}

pub struct Ready {
    pub grant_id: String,
    pub version: u64,
    pub consent_nonce: String,
    pub capture_generation: u64,
    pub prompt: ControlPrompt,
}

pub fn ready_from(g: &GrantView, ctx: Context) -> Result<Ready, NotReady> {
    if g.state != "approved" {
        return Err(NotReady::NotApproved(g.state.clone()));
    }
    let nonce = match g.consent_nonce.as_deref() {
        Some(n) if !n.is_empty() => n.to_string(),
        _ => return Err(NotReady::NoConsentNonce),
    };
    let server_gen = g.capture_generation.ok_or(NotReady::NoCaptureGeneration)?;
    if server_gen != ctx.local_capture_generation {
        return Err(NotReady::CaptureChanged { server: server_gen, local: ctx.local_capture_generation });
    }
    if g.capabilities.is_empty() {
        return Err(NotReady::NoCapabilities);
    }
    Ok(Ready {
        grant_id: g.id.clone(),
        version: g.version,
        consent_nonce: nonce,
        capture_generation: server_gen,
        prompt: ControlPrompt {
            controller_name: g.controller_name.clone(),
            controller_context: String::new(),
            meeting_title: ctx.meeting_title,
            device_name: g.device_name.clone(),
            display_label: ctx.display_label,
            // Exactly what the owner approved in the browser. Never widened here.
            capabilities: g.capabilities.clone(),
            stop_shortcut: ctx.stop_shortcut,
            recording: ctx.recording,
            public_broadcast: ctx.public_broadcast,
        },
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use shiksha_companion_core::clock::Mono;
    use shiksha_companion_core::consent::{ConsentDialog, OpenRefusal};

    fn grant() -> GrantView {
        GrantView {
            id: "g1".into(),
            version: 4,
            state: "approved".into(),
            controller_name: "Asha Rao".into(),
            device_name: "Front desk PC".into(),
            capabilities: vec!["pointer.move".into(), "keyboard.physical".into()],
            request_expires_at: None,
            capture_generation: Some(7),
            consent_nonce: Some("nonce".into()),
        }
    }

    fn ctx(recording: RecordingStatus) -> Context {
        Context {
            meeting_title: "Maths".into(),
            display_label: "Display 1".into(),
            recording,
            public_broadcast: false,
            stop_shortcut: "Ctrl+Alt+Shift+F12".into(),
            local_capture_generation: 7,
        }
    }

    #[test]
    fn an_approved_grant_becomes_a_prompt_from_the_servers_own_record() {
        let r = ready_from(&grant(), ctx(RecordingStatus::Known { recording: false })).ok().unwrap();
        assert_eq!(r.prompt.controller_name, "Asha Rao");
        assert_eq!(r.prompt.device_name, "Front desk PC");
        assert_eq!((r.grant_id.as_str(), r.version, r.capture_generation), ("g1", 4, 7));
    }

    #[test]
    fn capabilities_are_exactly_what_the_server_says_was_approved() {
        let r = ready_from(&grant(), ctx(RecordingStatus::Known { recording: false })).ok().unwrap();
        assert_eq!(r.prompt.capabilities, ["pointer.move", "keyboard.physical"]);
    }

    #[test]
    fn only_approved_is_worth_asking_about() {
        for st in ["requested", "active", "paused", "declined", "revoked", "expired", "completed", "failed", ""] {
            let mut g = grant();
            g.state = st.into();
            assert_eq!(
                ready_from(&g, ctx(RecordingStatus::Known { recording: false })).err(),
                Some(NotReady::NotApproved(st.into())),
                "{st}"
            );
        }
    }

    #[test]
    fn a_missing_or_empty_consent_nonce_is_not_ready() {
        let mut g = grant();
        g.consent_nonce = None;
        assert_eq!(ready_from(&g, ctx(RecordingStatus::Unknown)).err(), Some(NotReady::NoConsentNonce));
        g.consent_nonce = Some(String::new());
        assert_eq!(ready_from(&g, ctx(RecordingStatus::Unknown)).err(), Some(NotReady::NoConsentNonce));
    }

    #[test]
    fn a_grant_for_a_different_capture_is_not_ready() {
        let mut g = grant();
        g.capture_generation = Some(6);
        assert_eq!(
            ready_from(&g, ctx(RecordingStatus::Unknown)).err(),
            Some(NotReady::CaptureChanged { server: 6, local: 7 })
        );
        g.capture_generation = None;
        assert_eq!(ready_from(&g, ctx(RecordingStatus::Unknown)).err(), Some(NotReady::NoCaptureGeneration));
    }

    #[test]
    fn no_capabilities_is_not_ready() {
        let mut g = grant();
        g.capabilities.clear();
        assert_eq!(ready_from(&g, ctx(RecordingStatus::Unknown)).err(), Some(NotReady::NoCapabilities));
    }

    #[test]
    fn with_recording_policy_unknown_the_dialog_will_not_open() {
        // The contract gap, as a test: the grant has no recording flag, so today
        // the only honest value is Unknown, and the dialog refuses.
        let r = ready_from(&grant(), ctx(RecordingStatus::Unknown)).ok().unwrap();
        assert_eq!(ConsentDialog::open(Mono(0), r.prompt, false).err(), Some(OpenRefusal::PolicyUnknown));
    }

    #[test]
    fn with_policy_known_the_dialog_opens() {
        let r = ready_from(&grant(), ctx(RecordingStatus::Known { recording: false })).ok().unwrap();
        assert!(ConsentDialog::open(Mono(0), r.prompt, false).is_ok());
    }
}
