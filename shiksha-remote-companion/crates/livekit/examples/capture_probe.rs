//! Hands-on capture check. No server needed: it lists the screen sources, reports the
//! region each one actually covers, then runs a real capture for a few seconds into a
//! local video source and prints what happened.
//!
//! ```text
//! cargo run -p shiksha-companion-livekit --example capture_probe
//! ```
//! It prints sizes and counters only. It never saves or prints picture contents.

use std::time::Duration;

use shiksha_companion_livekit::capture::{list_sources, probe_region, Region, ScreenShare, State};

fn main() {
    // The SDK's video source needs a Tokio runtime to exist (it spawns a keep-alive task).
    let rt = tokio::runtime::Builder::new_multi_thread().worker_threads(1).enable_all().build().unwrap();
    let _guard = rt.enter();
    let sources = list_sources();
    println!("{} screen source(s)", sources.len());
    let mut first: Option<(shiksha_companion_livekit::capture::SourceInfo, Region)> = None;
    for s in &sources {
        let r = probe_region(s);
        println!("  id={} display_id={} title={:?} region={:?}", s.id, s.display_id, s.title, r);
        if first.is_none() {
            if let Some(r) = r {
                first = Some((s.clone(), r));
            }
        }
    }
    let Some((src, region)) = first else {
        println!("FAIL  no source produced a frame");
        return;
    };

    // 1. The honest run: the approved region is exactly what the source covers.
    let mut share = ScreenShare::start(src.clone(), region, 15).expect("start");
    std::thread::sleep(Duration::from_secs(3));
    println!(
        "approved region: state={:?} frames={} (~{} fps) saw_picture={}",
        share.state(),
        share.frames(),
        share.frames() / 3,
        share.saw_picture()
    );
    let ok = share.state() == State::Running && share.frames() > 10;
    share.stop();
    println!("{}  frames flowed for the approved display", if ok { "PASS" } else { "FAIL" });

    // 2. The safety check: approve a region that is NOT what the source covers.
    let wrong = Region { left: region.left + 1, ..region };
    let mut bad = ScreenShare::start(src, wrong, 15).expect("start");
    std::thread::sleep(Duration::from_secs(2));
    println!("wrong region:    state={:?} frames={}", bad.state(), bad.frames());
    let refused = bad.state() == State::Mismatch && bad.frames() == 0;
    bad.stop();
    println!("{}  a frame for a different region is never published", if refused { "PASS" } else { "FAIL" });
}
