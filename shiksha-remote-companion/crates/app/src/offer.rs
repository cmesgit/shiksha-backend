//! Which pending share request to put in front of the owner, and when not to.
//!
//! The heartbeat reports a pending request every 10 s until it is acted on or lapses. If
//! the owner says no (or the dialog times out), the same request is reported again on the
//! next heartbeat; without memory the companion would pop the dialog up again and again,
//! which is both a nuisance and a way to wear down a "no". So a request that was put to
//! the owner is not offered a second time. A *new* request (a different id) is.

use shiksha_companion_core::clock::Mono;
use shiksha_companion_transport::device_api::PendingHostBinding;

/// A heartbeat reply older than this is not trusted to still be true.
pub const MAX_AGE_MS: u64 = 15_000;

#[derive(Default)]
pub struct Offers {
    handled: Option<String>,
}

impl Offers {
    /// The request to offer now, if any. `pending` is the last heartbeat's report and when
    /// it was seen.
    pub fn next(&mut self, pending: Option<&(PendingHostBinding, Mono)>, now: Mono) -> Option<PendingHostBinding> {
        let Some((p, seen)) = pending else {
            // Nothing pending any more: the next request, even a re-created one, is new.
            self.handled = None;
            return None;
        };
        if now.since(*seen) > MAX_AGE_MS {
            return None;
        }
        if self.handled.as_deref() == Some(p.id.as_str()) {
            return None;
        }
        Some(p.clone())
    }

    /// The request was put to the owner (accepted, declined, timed out or failed). Do not
    /// offer it again.
    pub fn handled(&mut self, id: &str) {
        self.handled = Some(id.to_string());
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn p(id: &str) -> PendingHostBinding {
        PendingHostBinding {
            id: id.into(),
            session_kind: "group".into(),
            session_id: "s".into(),
            room_label: "Maths".into(),
            owner_name: "Asha".into(),
            expires_at: "e".into(),
        }
    }

    #[test]
    fn a_new_request_is_offered() {
        let mut o = Offers::default();
        assert_eq!(o.next(Some(&(p("a"), Mono(0))), Mono(100)).map(|x| x.id), Some("a".into()));
    }

    #[test]
    fn nothing_pending_offers_nothing() {
        let mut o = Offers::default();
        assert!(o.next(None, Mono(100)).is_none());
    }

    #[test]
    fn a_handled_request_is_not_offered_again_while_it_is_still_reported() {
        let mut o = Offers::default();
        o.handled("a");
        assert!(o.next(Some(&(p("a"), Mono(0))), Mono(100)).is_none());
        assert!(o.next(Some(&(p("a"), Mono(5_000))), Mono(5_100)).is_none());
    }

    #[test]
    fn a_different_request_is_offered_even_after_one_was_handled() {
        let mut o = Offers::default();
        o.handled("a");
        assert_eq!(o.next(Some(&(p("b"), Mono(0))), Mono(10)).map(|x| x.id), Some("b".into()));
    }

    #[test]
    fn once_nothing_is_pending_the_memory_clears_so_a_recreated_request_is_new() {
        let mut o = Offers::default();
        o.handled("a");
        assert!(o.next(None, Mono(10)).is_none());
        // The server reuses no ids, but the rule must not depend on that.
        assert!(o.next(Some(&(p("a"), Mono(20))), Mono(30)).is_some());
    }

    #[test]
    fn a_stale_report_is_not_trusted() {
        let mut o = Offers::default();
        assert!(o.next(Some(&(p("a"), Mono(0))), Mono(MAX_AGE_MS + 1)).is_none());
        assert!(o.next(Some(&(p("a"), Mono(0))), Mono(MAX_AGE_MS)).is_some());
    }
}
