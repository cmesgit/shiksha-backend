//! Publishing the captured screen as a LiveKit track, and reading back the identifiers
//! the server verifies.
//!
//! 🔴 Compile-checked only. Never run against a LiveKit server: whether the track
//! publishes, what its SID is and how the encoder behaves under load are untested.

use livekit::options::TrackPublishOptions;
use livekit::track::{LocalTrack, LocalVideoTrack, TrackSource};
use livekit::webrtc::video_source::native::NativeVideoSource;
use livekit::webrtc::video_source::RtcVideoSource;
use livekit::{Room, RoomError};

/// What `ready` and every heartbeat must carry.
pub struct Published {
    pub participant_sid: String,
    pub track_sid: String,
    /// Kept so the track can be unpublished.
    pub track: LocalVideoTrack,
}

#[derive(Debug)]
pub enum PublishScreenError {
    Publish(RoomError),
}

/// Publish `source` as the screen-share track. Nothing else is published: no audio, no
/// camera, and the room is joined with auto-subscribe off.
pub async fn publish_screen(room: &Room, source: NativeVideoSource) -> Result<Published, PublishScreenError> {
    let track = LocalVideoTrack::create_video_track("screen", RtcVideoSource::Native(source));
    let mut options = TrackPublishOptions::default();
    options.source = TrackSource::Screenshare;
    options.simulcast = false; // one clear stream; text is what matters
    let publication = room
        .local_participant()
        .publish_track(LocalTrack::Video(track.clone()), options)
        .await
        .map_err(PublishScreenError::Publish)?;
    Ok(Published {
        participant_sid: room.local_participant().sid().to_string(),
        track_sid: publication.sid().to_string(),
        track,
    })
}

/// Stop publishing. Best effort: closing the room removes the track anyway.
pub async fn unpublish_screen(room: &Room, p: &Published) {
    let _ = room.local_participant().unpublish_track(&p.track.sid()).await;
}
