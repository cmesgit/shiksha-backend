//! Screen capture of the one display the owner chose, via WebRTC's own capturer.
//!
//! Why this and not hand-written Windows capture: the SDK already ships the capturer
//! WebRTC itself uses, with a source list, an optional cursor and frames that carry
//! their own position and size. Nothing here talks to Windows directly.
//!
//! 🔴 **Coordinate safety (ADR-03).** A click is a normalised point on the captured
//! image, mapped to the display the owner approved. That is only safe if the frames
//! really are that display. So every frame's `(left, top, width, height)` is compared
//! with the approved display's bounds **exactly**; a frame that differs is dropped,
//! never published, and the state turns [`State::Mismatch`] so the owner of the share
//! ends it (the core ends any grant on a display change anyway).
//!
//! Not verified here: the screen track in a real LiveKit room. Only the capture and
//! conversion halves can run without a server.

use std::sync::atomic::{AtomicBool, AtomicU64, AtomicU8, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use livekit::webrtc::desktop_capturer::{
    CaptureError, CaptureSource, DesktopCaptureSourceType, DesktopCapturer, DesktopCapturerOptions,
};
use livekit::webrtc::native::yuv_helper;
use livekit::webrtc::video_frame::{I420Buffer, VideoFrame, VideoRotation};
use livekit::webrtc::video_source::native::NativeVideoSource;
use livekit::webrtc::video_source::VideoResolution;

/// A rectangle in virtual-desktop pixels.
#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub struct Region {
    pub left: i32,
    pub top: i32,
    pub width: i32,
    pub height: i32,
}

/// Exact, on purpose: "close enough" is how a click lands on the wrong pixel.
pub fn geometry_matches(frame: Region, approved: Region) -> bool {
    frame == approved
}

/// BGRA bytes (WebRTC's "ARGB" in memory order) to a fresh I420 buffer.
pub fn bgra_to_i420(data: &[u8], stride: u32, width: u32, height: u32) -> I420Buffer {
    let mut buf = I420Buffer::new(width, height);
    let (sy, su, sv) = buf.strides();
    let (dy, du, dv) = buf.data_mut();
    yuv_helper::argb_to_i420(data, stride, dy, sy, du, su, dv, sv, width as i32, height as i32);
    buf
}

#[derive(Clone, Debug)]
pub struct SourceInfo {
    pub id: u64,
    pub title: String,
    pub display_id: i64,
}

fn new_capturer() -> Option<DesktopCapturer> {
    let mut o = DesktopCapturerOptions::new(DesktopCaptureSourceType::Screen);
    // The controller needs to see where the pointer is.
    o.set_include_cursor(true);
    DesktopCapturer::new(o)
}

pub fn list_sources() -> Vec<SourceInfo> {
    new_capturer()
        .map(|c| {
            c.get_source_list()
                .into_iter()
                .map(|s: CaptureSource| SourceInfo { id: s.id(), title: s.title(), display_id: s.display_id() })
                .collect()
        })
        .unwrap_or_default()
}

/// Grab one frame from `source` and report the region it covers. The only way to know
/// which source is which display is to look at what comes back.
pub fn probe_region(source: &SourceInfo) -> Option<Region> {
    let mut cap = new_capturer()?;
    let got: Arc<Mutex<Option<Region>>> = Arc::new(Mutex::new(None));
    let g = got.clone();
    let src = cap.get_source_list().into_iter().find(|s| s.id() == source.id)?;
    cap.start_capture(Some(src), move |r| {
        if let Ok(f) = r {
            *g.lock().unwrap() = Some(Region { left: f.left(), top: f.top(), width: f.width(), height: f.height() });
        }
    });
    for _ in 0..40 {
        cap.capture_frame();
        if let Some(r) = *got.lock().unwrap() {
            return Some(r);
        }
        thread::sleep(Duration::from_millis(25));
    }
    None
}

/// The capture source that covers exactly `approved`, if any.
pub fn find_source(approved: Region) -> Option<SourceInfo> {
    list_sources().into_iter().find(|s| probe_region(s).is_some_and(|r| geometry_matches(r, approved)))
}

#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub enum State {
    Starting,
    Running,
    /// A frame came back with different geometry. Nothing was published from it.
    Mismatch,
    /// The capturer reported a permanent failure.
    Failed,
    Stopped,
}

const S_STARTING: u8 = 0;
const S_RUNNING: u8 = 1;
const S_MISMATCH: u8 = 2;
const S_FAILED: u8 = 3;
const S_STOPPED: u8 = 4;

/// A running capture feeding one video source. Dropping it stops the capture.
pub struct ScreenShare {
    source: NativeVideoSource,
    stop: Arc<AtomicBool>,
    state: Arc<AtomicU8>,
    frames: Arc<AtomicU64>,
    lit: Arc<AtomicBool>,
    join: Option<JoinHandle<()>>,
}

impl ScreenShare {
    /// Start capturing `source`, which must cover exactly `approved`, at about `fps`.
    ///
    /// 🔴 Call from inside a Tokio runtime: the SDK's video source spawns a keep-alive
    /// task and panics without one.
    pub fn start(source: SourceInfo, approved: Region, fps: u32) -> Result<Self, &'static str> {
        if approved.width <= 0 || approved.height <= 0 || fps == 0 || fps > 60 {
            return Err("bad_parameters");
        }
        let video = NativeVideoSource::new(
            VideoResolution { width: approved.width as u32, height: approved.height as u32 },
            true, // a screencast: the encoder favours sharp text over smooth motion
        );
        let stop = Arc::new(AtomicBool::new(false));
        let state = Arc::new(AtomicU8::new(S_STARTING));
        let frames = Arc::new(AtomicU64::new(0));
        let lit = Arc::new(AtomicBool::new(false));

        let (v, st, sp, fr, lt) = (video.clone(), state.clone(), stop.clone(), frames.clone(), lit.clone());
        let join = thread::Builder::new()
            .name("screen-capture".into())
            .spawn(move || {
                let Some(mut cap) = new_capturer() else {
                    st.store(S_FAILED, Ordering::SeqCst);
                    return;
                };
                let Some(src) = cap.get_source_list().into_iter().find(|s| s.id() == source.id) else {
                    st.store(S_FAILED, Ordering::SeqCst);
                    return;
                };
                let t0 = Instant::now();
                let (cv, cst, cfr, clt) = (v.clone(), st.clone(), fr.clone(), lt.clone());
                cap.start_capture(Some(src), move |res| match res {
                    Ok(f) => {
                        let got = Region { left: f.left(), top: f.top(), width: f.width(), height: f.height() };
                        if !geometry_matches(got, approved) {
                            // Never publish a frame that is not the approved display.
                            cst.store(S_MISMATCH, Ordering::SeqCst);
                            return;
                        }
                        let buf = bgra_to_i420(f.data(), f.stride(), got.width as u32, got.height as u32);
                        let n = cfr.load(Ordering::Relaxed);
                        if n % 15 == 0 {
                            // Cheap diagnostic: is the picture all zeros? Sampled, not scanned.
                            let (y, _, _) = buf.data();
                            clt.store(y.iter().step_by(997).any(|&b| b > 16), Ordering::Relaxed);
                        }
                        let mut frame = VideoFrame::new(VideoRotation::VideoRotation0, buf);
                        frame.timestamp_us = t0.elapsed().as_micros() as i64;
                        cv.capture_frame(&frame);
                        cfr.fetch_add(1, Ordering::Relaxed);
                        if cst.load(Ordering::SeqCst) == S_STARTING {
                            cst.store(S_RUNNING, Ordering::SeqCst);
                        }
                    }
                    Err(CaptureError::Temporary) => {}
                    Err(CaptureError::Permanent) => cst.store(S_FAILED, Ordering::SeqCst),
                });
                let period = Duration::from_micros(1_000_000 / u64::from(fps));
                while !sp.load(Ordering::SeqCst) {
                    let began = Instant::now();
                    cap.capture_frame();
                    if matches!(st.load(Ordering::SeqCst), S_MISMATCH | S_FAILED) {
                        break;
                    }
                    if let Some(rest) = period.checked_sub(began.elapsed()) {
                        thread::sleep(rest);
                    }
                }
                if st.load(Ordering::SeqCst) < S_MISMATCH {
                    st.store(S_STOPPED, Ordering::SeqCst);
                }
            })
            .map_err(|_| "thread")?;

        Ok(Self { source: video, stop, state, frames, lit, join: Some(join) })
    }

    /// The source to wrap in a local video track and publish.
    pub fn source(&self) -> NativeVideoSource {
        self.source.clone()
    }

    pub fn state(&self) -> State {
        match self.state.load(Ordering::SeqCst) {
            S_STARTING => State::Starting,
            S_RUNNING => State::Running,
            S_MISMATCH => State::Mismatch,
            S_FAILED => State::Failed,
            _ => State::Stopped,
        }
    }

    pub fn frames(&self) -> u64 {
        self.frames.load(Ordering::Relaxed)
    }

    /// Diagnostic only: did a sampled frame contain anything but black?
    pub fn saw_picture(&self) -> bool {
        self.lit.load(Ordering::Relaxed)
    }

    pub fn stop(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
        if let Some(j) = self.join.take() {
            let _ = j.join();
        }
    }
}

impl Drop for ScreenShare {
    fn drop(&mut self) {
        self.stop();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use livekit::webrtc::video_frame::VideoBuffer;

    const R: Region = Region { left: 0, top: 0, width: 1920, height: 1080 };

    #[test]
    fn geometry_must_match_exactly() {
        assert!(geometry_matches(R, R));
        for bad in [
            Region { left: 1, ..R },
            Region { top: -1, ..R },
            Region { width: 1919, ..R },
            Region { height: 1081, ..R },
        ] {
            assert!(!geometry_matches(bad, R), "{bad:?}");
        }
    }

    /// A solid-colour BGRA frame.
    fn solid(b: u8, g: u8, r: u8, w: u32, h: u32) -> Vec<u8> {
        (0..w * h).flat_map(|_| [b, g, r, 255]).collect()
    }

    fn mean(plane: &[u8]) -> i32 {
        plane.iter().map(|&x| i32::from(x)).sum::<i32>() / plane.len() as i32
    }

    fn near(a: i32, b: i32) -> bool {
        (a - b).abs() <= 3
    }

    #[test]
    fn known_colours_convert_to_the_expected_bt601_values() {
        // (b, g, r) -> (Y, U, V), studio swing, as libyuv produces them.
        for ((b, g, r), (ey, eu, ev)) in [
            ((0, 0, 0), (16, 128, 128)),
            ((255, 255, 255), (235, 128, 128)),
            ((0, 0, 255), (81, 90, 240)),
            ((0, 255, 0), (145, 54, 34)),
            ((255, 0, 0), (41, 240, 110)),
        ] {
            let buf = bgra_to_i420(&solid(b, g, r, 16, 16), 16 * 4, 16, 16);
            let (y, u, v) = buf.data();
            let (my, mu, mv) = (mean(&y[..16 * 16]), mean(&u[..8 * 8]), mean(&v[..8 * 8]));
            assert!(near(my, ey) && near(mu, eu) && near(mv, ev), "bgr=({b},{g},{r}): got ({my},{mu},{mv}), want ({ey},{eu},{ev})");
        }
    }

    #[test]
    fn odd_sizes_do_not_panic_and_keep_their_dimensions() {
        for (w, h) in [(1u32, 1u32), (3, 3), (17, 5), (1919, 1079)] {
            let buf = bgra_to_i420(&solid(10, 20, 30, w, h), w * 4, w, h);
            assert_eq!((buf.width(), buf.height()), (w, h));
        }
    }

    #[test]
    fn a_stride_wider_than_the_row_is_honoured() {
        // Rows padded to 64 bytes: the padding must not leak into the picture.
        let (w, h, stride) = (8u32, 8u32, 64u32);
        let mut data = vec![0u8; (stride * h) as usize];
        for row in 0..h {
            for x in 0..w {
                let i = (row * stride + x * 4) as usize;
                data[i..i + 4].copy_from_slice(&[255, 255, 255, 255]); // white pixels
            }
        }
        let buf = bgra_to_i420(&data, stride, w, h);
        let (y, _, _) = buf.data();
        assert!(near(mean(&y[..(8 * 8)]), 235), "padding bytes (zero) were read as picture");
    }

    #[test]
    fn bad_parameters_are_refused_before_any_thread_starts() {
        let s = SourceInfo { id: 0, title: String::new(), display_id: 0 };
        assert!(ScreenShare::start(s.clone(), Region { width: 0, ..R }, 15).is_err());
        assert!(ScreenShare::start(s.clone(), R, 0).is_err());
        assert!(ScreenShare::start(s, R, 120).is_err());
    }
}
