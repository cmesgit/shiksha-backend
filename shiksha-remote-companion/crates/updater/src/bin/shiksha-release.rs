//! Offline release tool (RC-028). Runs on the release machine, never on a
//! server and never inside the companion.
//!
//!   shiksha-release keygen  <key-file>                       # new release key; prints kid + public key
//!   shiksha-release keyinfo <key-file>                       # the kid of a key
//!   shiksha-release manifest --artifact F --version V --sequence N --os windows --arch x64
//!                            --channel pilot --url URL [--days 30] [--min-protocol 1]
//!                            [--recovery] [--unsigned]       # manifest JSON on stdout
//!   shiksha-release sign    <key-file> <kid> <manifest.json> # detached signature on stdout
//!   shiksha-release verify  <kid>=<public-b64> <manifest.json> <manifest.sig>
//!                            --version V --sequence N --channel C --os O --arch A [--allow-unsigned]
//!
//! The key file holds the 32-byte Ed25519 seed, base64, created mode 0600.
//! 🔴 Keep it OFFLINE (a USB stick in a drawer). Anyone holding it can push
//! code that runs on every student's and teacher's PC.

use base64::engine::general_purpose::STANDARD as B64;
use base64::Engine as _;
use ed25519_dalek::SigningKey;
use serde_json::json;
use sha2::{Digest, Sha256};
use shiksha_companion_updater as up;
use std::process::ExitCode;
use std::time::{SystemTime, UNIX_EPOCH};

fn die(msg: &str) -> ExitCode {
    eprintln!("shiksha-release: {msg}");
    ExitCode::from(2)
}

fn now() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs()
}

fn flag(args: &[String], name: &str) -> Option<String> {
    args.iter().position(|a| a == name).and_then(|i| args.get(i + 1)).cloned()
}

fn read_key(path: &str) -> Result<SigningKey, String> {
    let text = std::fs::read_to_string(path).map_err(|e| format!("{path}: {e}"))?;
    let raw = B64.decode(text.trim()).map_err(|_| "key file is not base64".to_string())?;
    let seed: [u8; 32] = raw.try_into().map_err(|_| "key must be 32 bytes".to_string())?;
    Ok(SigningKey::from_bytes(&seed))
}

fn kid_for(public: &[u8; 32]) -> String {
    format!("rel-{}", &up::hex(&Sha256::digest(public))[..12])
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    match args.first().map(String::as_str) {
        Some("keygen") => {
            let Some(path) = args.get(1) else { return die("keygen <key-file>") };
            if std::path::Path::new(path).exists() {
                return die("refusing to overwrite an existing key file");
            }
            let mut seed = [0u8; 32];
            if getrandom::getrandom(&mut seed).is_err() {
                return die("no OS randomness");
            }
            let key = SigningKey::from_bytes(&seed);
            let mut opts = std::fs::OpenOptions::new();
            opts.write(true).create_new(true);
            #[cfg(unix)]
            {
                use std::os::unix::fs::OpenOptionsExt;
                opts.mode(0o600);
            }
            let mut f = match opts.open(path) {
                Ok(f) => f,
                Err(e) => return die(&format!("{path}: {e}")),
            };
            use std::io::Write;
            if writeln!(f, "{}", B64.encode(seed)).is_err() {
                return die("could not write the key");
            }
            let public = key.verifying_key().to_bytes();
            println!("kid        {}", kid_for(&public));
            println!("public     {}", B64.encode(public));
            println!("pin it in  crates/updater/src/lib.rs PINNED_RELEASE_KEYS as");
            println!("           (\"{}\", {:?}),", kid_for(&public), public);
            ExitCode::SUCCESS
        }
        Some("keyinfo") => {
            let Some(path) = args.get(1) else { return die("keyinfo <key-file>") };
            match read_key(path) {
                Ok(k) => {
                    println!("{}", kid_for(&k.verifying_key().to_bytes()));
                    ExitCode::SUCCESS
                }
                Err(e) => die(&e),
            }
        }
        Some("manifest") => {
            let need = |n: &str| flag(&args, n).ok_or_else(|| format!("missing {n}"));
            let run = || -> Result<String, String> {
                let artifact = need("--artifact")?;
                let bytes = std::fs::read(&artifact).map_err(|e| format!("{artifact}: {e}"))?;
                let name = std::path::Path::new(&artifact)
                    .file_name().and_then(|n| n.to_str()).ok_or("bad artifact name")?.to_string();
                let version = need("--version")?;
                up::Version::parse(&version).ok_or("version must be major.minor.patch")?;
                let sequence: u64 = need("--sequence")?.parse().map_err(|_| "bad --sequence")?;
                let days: u64 = flag(&args, "--days").unwrap_or_else(|| "30".into()).parse().map_err(|_| "bad --days")?;
                if days == 0 || days > 90 {
                    return Err("--days must be 1..90".into());
                }
                let min_protocol: u64 = flag(&args, "--min-protocol").unwrap_or_else(|| "1".into())
                    .parse().map_err(|_| "bad --min-protocol")?;
                let issued = now();
                let m = json!({
                    "schema": up::SCHEMA, "product": up::PRODUCT,
                    "channel": need("--channel")?, "version": version, "sequence": sequence,
                    "os": need("--os")?, "arch": need("--arch")?,
                    "artifact": {
                        "name": name, "url": need("--url")?, "size": bytes.len(),
                        "sha256": up::hex(&Sha256::digest(&bytes)),
                    },
                    "min_protocol": min_protocol, "issued_at": issued,
                    "expires_at": issued + days * 86400,
                    "recovery": args.iter().any(|a| a == "--recovery"),
                    "authenticode": if args.iter().any(|a| a == "--unsigned") { "unsigned" } else { "signed" },
                });
                Ok(serde_json::to_string_pretty(&m).unwrap())
            };
            match run() {
                Ok(s) => {
                    println!("{s}");
                    ExitCode::SUCCESS
                }
                Err(e) => die(&e),
            }
        }
        Some("sign") => {
            let (Some(kf), Some(kid), Some(mf)) = (args.get(1), args.get(2), args.get(3)) else {
                return die("sign <key-file> <kid> <manifest.json>");
            };
            let key = match read_key(kf) {
                Ok(k) => k,
                Err(e) => return die(&e),
            };
            if kid_for(&key.verifying_key().to_bytes()) != *kid {
                return die("that kid does not belong to this key");
            }
            let bytes = match std::fs::read(mf) {
                Ok(b) => b,
                Err(e) => return die(&format!("{mf}: {e}")),
            };
            println!("{}", String::from_utf8(up::sign(&bytes, kid, &key)).unwrap());
            ExitCode::SUCCESS
        }
        Some("verify") => {
            let (Some(pin), Some(mf), Some(sf)) = (args.get(1), args.get(2), args.get(3)) else {
                return die("verify <kid>=<public-b64> <manifest.json> <manifest.sig> --version … ");
            };
            let run = || -> Result<up::Update, String> {
                let (kid, pubb64) = pin.split_once('=').ok_or("pin is kid=public")?;
                let raw: [u8; 32] = B64.decode(pubb64).map_err(|_| "public not base64")?
                    .try_into().map_err(|_| "public must be 32 bytes")?;
                let need = |n: &str| flag(&args, n).ok_or_else(|| format!("missing {n}"));
                let installed = up::Installed {
                    version: up::Version::parse(&need("--version")?).ok_or("bad --version")?,
                    sequence: need("--sequence")?.parse().map_err(|_| "bad --sequence")?,
                    channel: need("--channel")?,
                    os: match need("--os")?.as_str() {
                        "windows" => up::Os::Windows, "macos" => up::Os::Macos, "linux" => up::Os::Linux,
                        _ => return Err("bad --os".into()),
                    },
                    arch: match need("--arch")?.as_str() {
                        "x64" => up::Arch::X64, "arm64" => up::Arch::Arm64, _ => return Err("bad --arch".into()),
                    },
                    server_protocol: flag(&args, "--server-protocol").unwrap_or_else(|| "1".into())
                        .parse().map_err(|_| "bad --server-protocol")?,
                    allow_unsigned_artifact: args.iter().any(|a| a == "--allow-unsigned"),
                };
                let m = std::fs::read(mf).map_err(|e| format!("{mf}: {e}"))?;
                let s = std::fs::read(sf).map_err(|e| format!("{sf}: {e}"))?;
                let trust = up::Trust::from_raw([(kid.to_string(), raw)]);
                up::verify_manifest(&m, s.trim_ascii(), &trust, &installed, now()).map_err(|e| e.to_string())
            };
            match run() {
                Ok(u) => {
                    println!("OK  {} sequence {} → {}", u.version, u.sequence, u.artifact.name);
                    ExitCode::SUCCESS
                }
                Err(e) => {
                    eprintln!("REJECTED  {e}");
                    ExitCode::from(1)
                }
            }
        }
        _ => die("keygen | manifest | sign | verify  (see the source header)"),
    }
}
