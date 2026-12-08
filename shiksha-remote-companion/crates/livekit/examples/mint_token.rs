//! Mint a LiveKit access token with the same grants the backend gives, for poking a dev
//! server by hand (or for the cross-check against LiveKit's own Python verifier).
//!
//! ```text
//! cargo run -p shiksha-companion-livekit --features testkit --example mint_token -- \
//!     <companion|participant|publisher> <room> <identity> [api_key] [api_secret] [now_unix]
//! ```
//! Prints the token and nothing else. `now_unix` is optional and only there so the output is
//! reproducible.

use shiksha_companion_livekit::testkit::{companion_grants, mint_token, participant_grants, publisher_grants};

fn main() {
    let a: Vec<String> = std::env::args().skip(1).collect();
    if a.len() < 3 {
        eprintln!("usage: mint_token <companion|participant|publisher> <room> <identity> [api_key] [api_secret] [now_unix]");
        std::process::exit(2);
    }
    let grants = match a[0].as_str() {
        "companion" => companion_grants(&a[1]),
        "participant" => participant_grants(&a[1]),
        "publisher" => publisher_grants(&a[1]),
        other => {
            eprintln!("unknown role {other:?}");
            std::process::exit(2);
        }
    };
    let key = a.get(3).map(String::as_str).unwrap_or("devkey");
    let secret = a.get(4).map(String::as_str).unwrap_or("secret");
    let now = a
        .get(5)
        .and_then(|n| n.parse().ok())
        .unwrap_or_else(|| std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0));
    println!("{}", mint_token(key, secret, &a[2], &a[2], &grants, now, 300));
}
