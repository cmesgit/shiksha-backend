//! Verified companion updates (RC-028).
//!
//! `companion-architecture.md` §"Distribution and update" is the spec:
//!
//! > Update manifest: version, monotonic release sequence, OS/arch, artifact
//! > SHA-256/size, minimum compatible protocol, release expiry and detached
//! > signature. Verify manifest signature and artifact signature/hash before
//! > execution; reject rollback except an explicitly signed recovery release.
//! > […] install only after control/sharing stops, with visible notice.
//!
//! This crate decides **whether** an update may be staged and installed. It
//! never executes anything: running the installer is the platform adapter's
//! job, and it may only run a file [`stage_artifact`] returned, after
//! [`may_install`] said yes.
//!
//! ## Trust
//!
//! The manifest is signed with Ed25519 by an **offline** release key. The
//! companion pins the public keys at build time ([`Trust`]); a manifest signed
//! by any other key — including the server's control-token key, which lives on
//! an internet-facing box — is refused. The artifact is bound to the manifest
//! by SHA-256 and exact size, so a signed manifest covers the installer bytes
//! even before (and independently of) Windows Authenticode.
//!
//! ## Rollback
//!
//! `sequence` is a release counter that only ever goes up. Every accepted
//! manifest must carry a sequence **strictly greater** than the installed one,
//! so an old, validly signed manifest can never be replayed. Going back to
//! older *code* is still possible, but only as a new release: a higher
//! sequence with `"recovery": true`. A lower version without that flag is
//! refused even when the signature is good.
//!
//! ## What is decided elsewhere
//!
//! * Authenticode (Windows' own signature on the installer) is checked by the
//!   platform adapter with WinVerifyTrust before execution, when the manifest
//!   says `"authenticode": "signed"`. Unsigned pilot builds are accepted only
//!   when [`Installed::allow_unsigned_artifact`] is set.
//! * The download itself (HTTP, retries) is the caller's; [`stage_artifact`]
//!   takes any reader and refuses anything that does not match.

use base64::engine::general_purpose::STANDARD as B64;
use base64::Engine as _;
use ed25519_dalek::{Signature, VerifyingKey};
use serde_json::{Map, Value};
use sha2::{Digest, Sha256};
use std::fmt;
use std::fs;
use std::io::{Read, Write};
use std::path::{Path, PathBuf};

pub const PRODUCT: &str = "shiksha-remote-companion";
pub const SCHEMA: u64 = 1;
/// A release manifest may not claim to be valid for longer than this.
pub const MAX_VALIDITY_SECS: u64 = 90 * 24 * 3600;
/// Tolerated clock skew for `issued_at` in the future.
pub const MAX_SKEW_SECS: u64 = 5 * 60;
/// Ceiling on the installer size. The measured build is a few tens of MB;
/// this only stops a manifest from asking us to fill the disk.
pub const MAX_ARTIFACT_BYTES: u64 = 512 * 1024 * 1024;
const MAX_MANIFEST_BYTES: usize = 16 * 1024;

/// Pinned release keys: `(kid, 32-byte Ed25519 public key)`.
///
/// 🔴 The production list is EMPTY until the owner generates the offline key
/// (`shiksha-release keygen`, `release/README.md`). With no key, every update
/// is refused — failing closed is the point.
pub const PINNED_RELEASE_KEYS: &[(&str, [u8; 32])] = &[];

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Reject {
    Malformed(&'static str),
    UnknownField(String),
    UnknownKey,
    BadSignature,
    WrongProduct,
    WrongChannel,
    WrongPlatform,
    NotYetValid,
    Expired,
    ValidityTooLong,
    /// Sequence not strictly greater than the installed one: a replay.
    Rollback,
    /// Lower version without an explicit, signed `recovery: true`.
    Downgrade,
    /// The release needs a newer server protocol than the server speaks.
    ProtocolTooNew,
    UnsignedArtifact,
    BadArtifactName,
    ArtifactTooLarge,
    ArtifactSizeMismatch,
    ArtifactHashMismatch,
    ControlOrSharingActive,
    Io(String),
}

impl fmt::Display for Reject {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{self:?}")
    }
}

impl std::error::Error for Reject {}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Os {
    Windows,
    Macos,
    Linux,
}

impl Os {
    fn parse(s: &str) -> Option<Os> {
        match s {
            "windows" => Some(Os::Windows),
            "macos" => Some(Os::Macos),
            "linux" => Some(Os::Linux),
            _ => None,
        }
    }
    pub fn as_str(self) -> &'static str {
        match self {
            Os::Windows => "windows",
            Os::Macos => "macos",
            Os::Linux => "linux",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Arch {
    X64,
    Arm64,
}

impl Arch {
    fn parse(s: &str) -> Option<Arch> {
        match s {
            "x64" => Some(Arch::X64),
            "arm64" => Some(Arch::Arm64),
            _ => None,
        }
    }
    pub fn as_str(self) -> &'static str {
        match self {
            Arch::X64 => "x64",
            Arch::Arm64 => "arm64",
        }
    }
}

/// `major.minor.patch`, each ≤ u32. Nothing else (no pre-release tags): the
/// version is compared, and a string the comparison cannot order is refused.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub struct Version(pub u32, pub u32, pub u32);

impl Version {
    pub fn parse(s: &str) -> Option<Version> {
        if s.len() > 32 {
            return None;
        }
        let mut it = s.split('.');
        let mut n = || -> Option<u32> {
            let p = it.next()?;
            if p.is_empty() || p.len() > 9 || !p.bytes().all(|b| b.is_ascii_digit()) {
                return None;
            }
            if p.len() > 1 && p.starts_with('0') {
                return None;
            }
            p.parse().ok()
        };
        let v = Version(n()?, n()?, n()?);
        if it.next().is_some() {
            return None;
        }
        Some(v)
    }
}

impl fmt::Display for Version {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}.{}.{}", self.0, self.1, self.2)
    }
}

/// What is running now, and the local policy.
#[derive(Clone, Debug)]
pub struct Installed {
    pub version: Version,
    pub sequence: u64,
    pub channel: String,
    pub os: Os,
    pub arch: Arch,
    /// The collaboration protocol version the server speaks.
    pub server_protocol: u64,
    /// Pilot builds before the code-signing certificate exists. Never set in
    /// a build meant for students at large.
    pub allow_unsigned_artifact: bool,
}

/// The pinned keys a manifest may be signed with.
#[derive(Clone, Debug, Default)]
pub struct Trust {
    keys: Vec<(String, VerifyingKey)>,
}

impl Trust {
    pub fn pinned() -> Trust {
        Trust::from_raw(PINNED_RELEASE_KEYS.iter().map(|(k, b)| (k.to_string(), *b)))
    }
    pub fn from_raw<I: IntoIterator<Item = (String, [u8; 32])>>(keys: I) -> Trust {
        Trust {
            keys: keys
                .into_iter()
                .filter_map(|(kid, raw)| VerifyingKey::from_bytes(&raw).ok().map(|k| (kid, k)))
                .collect(),
        }
    }
    fn get(&self, kid: &str) -> Option<&VerifyingKey> {
        self.keys.iter().find(|(k, _)| k == kid).map(|(_, v)| v)
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Artifact {
    pub name: String,
    pub url: String,
    pub size: u64,
    pub sha256: [u8; 32],
}

/// A manifest that passed every check against [`Installed`].
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Update {
    pub version: Version,
    pub sequence: u64,
    pub channel: String,
    pub recovery: bool,
    pub authenticode_signed: bool,
    pub min_protocol: u64,
    pub expires_at: u64,
    pub artifact: Artifact,
}

const MANIFEST_FIELDS: &[&str] = &[
    "schema", "product", "channel", "version", "sequence", "os", "arch", "artifact",
    "min_protocol", "issued_at", "expires_at", "recovery", "authenticode",
];
const ARTIFACT_FIELDS: &[&str] = &["name", "url", "size", "sha256"];
const SIG_FIELDS: &[&str] = &["kid", "alg", "sig"];

fn only_fields(o: &Map<String, Value>, allowed: &[&str]) -> Result<(), Reject> {
    for k in o.keys() {
        if !allowed.contains(&k.as_str()) {
            return Err(Reject::UnknownField(k.chars().take(40).collect()));
        }
    }
    Ok(())
}

fn s<'a>(o: &'a Map<String, Value>, k: &'static str) -> Result<&'a str, Reject> {
    o.get(k).and_then(Value::as_str).ok_or(Reject::Malformed(k))
}

fn u<'a>(o: &'a Map<String, Value>, k: &'static str) -> Result<u64, Reject> {
    o.get(k).and_then(Value::as_u64).ok_or(Reject::Malformed(k))
}

fn b(o: &Map<String, Value>, k: &'static str) -> Result<bool, Reject> {
    o.get(k).and_then(Value::as_bool).ok_or(Reject::Malformed(k))
}

fn hex32(s: &str) -> Option<[u8; 32]> {
    if s.len() != 64 {
        return None;
    }
    let mut out = [0u8; 32];
    for (i, chunk) in s.as_bytes().chunks(2).enumerate() {
        let hi = (chunk[0] as char).to_digit(16)?;
        let lo = (chunk[1] as char).to_digit(16)?;
        if chunk.iter().any(|c| c.is_ascii_uppercase()) {
            return None; // one spelling per digest
        }
        out[i] = (hi * 16 + lo) as u8;
    }
    Some(out)
}

pub fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// An installer name we are willing to write to disk and hand to the OS:
/// no path, no spaces, no shell metacharacters, a known extension.
fn safe_artifact_name(name: &str, os: Os) -> bool {
    let ok_chars = !name.is_empty()
        && name.len() <= 80
        && !name.starts_with('.')
        && name.bytes().all(|c| c.is_ascii_alphanumeric() || b"._-".contains(&c));
    let ext = match os {
        Os::Windows => [".exe", ".msi", ".msix"].iter().any(|e| name.ends_with(e)),
        Os::Macos => [".pkg", ".dmg"].iter().any(|e| name.ends_with(e)),
        Os::Linux => [".deb", ".rpm", ".AppImage", ".tar.gz"].iter().any(|e| name.ends_with(e)),
    };
    ok_chars && ext
}

/// Verify a manifest and its detached signature against what is installed.
///
/// `manifest` must be the exact bytes that were signed. `now` is Unix seconds.
pub fn verify_manifest(
    manifest: &[u8],
    signature: &[u8],
    trust: &Trust,
    installed: &Installed,
    now: u64,
) -> Result<Update, Reject> {
    if manifest.len() > MAX_MANIFEST_BYTES || signature.len() > 1024 {
        return Err(Reject::Malformed("size"));
    }
    // 1. The signature, over the raw bytes, BEFORE looking at the content:
    //    nothing in an unsigned manifest gets to influence a decision.
    let sig: Value = serde_json::from_slice(signature).map_err(|_| Reject::Malformed("signature"))?;
    let sig = sig.as_object().ok_or(Reject::Malformed("signature"))?;
    only_fields(sig, SIG_FIELDS)?;
    if s(sig, "alg")? != "Ed25519" {
        return Err(Reject::Malformed("alg"));
    }
    let key = trust.get(s(sig, "kid")?).ok_or(Reject::UnknownKey)?;
    let raw = B64.decode(s(sig, "sig")?).map_err(|_| Reject::Malformed("sig"))?;
    let raw: [u8; 64] = raw.try_into().map_err(|_| Reject::Malformed("sig"))?;
    key.verify_strict(manifest, &Signature::from_bytes(&raw))
        .map_err(|_| Reject::BadSignature)?;

    // 2. The content.
    let m: Value = serde_json::from_slice(manifest).map_err(|_| Reject::Malformed("json"))?;
    let m = m.as_object().ok_or(Reject::Malformed("json"))?;
    only_fields(m, MANIFEST_FIELDS)?;
    if u(m, "schema")? != SCHEMA {
        return Err(Reject::Malformed("schema"));
    }
    if s(m, "product")? != PRODUCT {
        return Err(Reject::WrongProduct);
    }
    let channel = s(m, "channel")?;
    if channel != installed.channel {
        return Err(Reject::WrongChannel);
    }
    let os = Os::parse(s(m, "os")?).ok_or(Reject::Malformed("os"))?;
    let arch = Arch::parse(s(m, "arch")?).ok_or(Reject::Malformed("arch"))?;
    if os != installed.os || arch != installed.arch {
        return Err(Reject::WrongPlatform);
    }

    let issued = u(m, "issued_at")?;
    let expires = u(m, "expires_at")?;
    if expires <= issued || expires - issued > MAX_VALIDITY_SECS {
        return Err(Reject::ValidityTooLong);
    }
    if issued > now.saturating_add(MAX_SKEW_SECS) {
        return Err(Reject::NotYetValid);
    }
    if now >= expires {
        return Err(Reject::Expired);
    }

    let version = Version::parse(s(m, "version")?).ok_or(Reject::Malformed("version"))?;
    let sequence = u(m, "sequence")?;
    let recovery = b(m, "recovery")?;
    if sequence <= installed.sequence {
        return Err(Reject::Rollback);
    }
    if version < installed.version && !recovery {
        return Err(Reject::Downgrade);
    }

    let min_protocol = u(m, "min_protocol")?;
    if min_protocol > installed.server_protocol {
        return Err(Reject::ProtocolTooNew);
    }

    let authenticode_signed = match s(m, "authenticode")? {
        "signed" => true,
        "unsigned" => false,
        _ => return Err(Reject::Malformed("authenticode")),
    };
    if !authenticode_signed && os == Os::Windows && !installed.allow_unsigned_artifact {
        return Err(Reject::UnsignedArtifact);
    }

    let a = m.get("artifact").and_then(Value::as_object).ok_or(Reject::Malformed("artifact"))?;
    only_fields(a, ARTIFACT_FIELDS)?;
    let name = s(a, "name")?;
    if !safe_artifact_name(name, os) {
        return Err(Reject::BadArtifactName);
    }
    let url = s(a, "url")?;
    if !url.starts_with("https://") || url.len() > 512 || url.chars().any(char::is_whitespace) {
        return Err(Reject::Malformed("url"));
    }
    let size = u(a, "size")?;
    if size == 0 || size > MAX_ARTIFACT_BYTES {
        return Err(Reject::ArtifactTooLarge);
    }
    let sha256 = hex32(s(a, "sha256")?).ok_or(Reject::Malformed("sha256"))?;

    Ok(Update {
        version,
        sequence,
        channel: channel.to_string(),
        recovery,
        authenticode_signed,
        min_protocol,
        expires_at: expires,
        artifact: Artifact { name: name.to_string(), url: url.to_string(), size, sha256 },
    })
}

/// Stream a download into `dir`, checking size and SHA-256 against the
/// verified manifest. Returns the path of the staged file only if every byte
/// matched; otherwise nothing is left behind.
///
/// The partial file never has the final name, so a crash mid-download cannot
/// leave something that looks staged.
pub fn stage_artifact<R: Read>(dir: &Path, mut body: R, update: &Update) -> Result<PathBuf, Reject> {
    let io = |e: std::io::Error| Reject::Io(e.kind().to_string());
    fs::create_dir_all(dir).map_err(io)?;
    let partial = dir.join(format!(".partial-{}", update.sequence));
    let final_path = dir.join(format!("{}-{}", update.sequence, update.artifact.name));
    let result = (|| {
        let mut out = fs::File::create(&partial).map_err(io)?;
        let mut hasher = Sha256::new();
        let mut seen: u64 = 0;
        let mut buf = vec![0u8; 64 * 1024];
        loop {
            let n = body.read(&mut buf).map_err(io)?;
            if n == 0 {
                break;
            }
            seen += n as u64;
            if seen > update.artifact.size {
                return Err(Reject::ArtifactSizeMismatch); // stop reading at once
            }
            hasher.update(&buf[..n]);
            out.write_all(&buf[..n]).map_err(io)?;
        }
        if seen != update.artifact.size {
            return Err(Reject::ArtifactSizeMismatch);
        }
        if hasher.finalize().as_slice() != update.artifact.sha256 {
            return Err(Reject::ArtifactHashMismatch);
        }
        out.sync_all().map_err(io)?;
        drop(out);
        fs::rename(&partial, &final_path).map_err(io)?;
        Ok(final_path.clone())
    })();
    if result.is_err() {
        let _ = fs::remove_file(&partial);
    }
    result
}

/// What the companion is doing right now.
#[derive(Clone, Copy, Debug, Default)]
pub struct Activity {
    pub sharing: bool,
    pub control_active: bool,
}

/// An update installs only when nobody is sharing or controlling. Never
/// mid-class, never under someone's hands.
pub fn may_install(activity: Activity) -> Result<(), Reject> {
    if activity.sharing || activity.control_active {
        return Err(Reject::ControlOrSharingActive);
    }
    Ok(())
}

/// Sign `manifest` bytes. Used by the offline release tool only; the
/// companion never holds a signing key.
pub fn sign(manifest: &[u8], kid: &str, key: &ed25519_dalek::SigningKey) -> Vec<u8> {
    use ed25519_dalek::Signer as _;
    let sig = key.sign(manifest);
    let mut o = Map::new();
    o.insert("kid".into(), Value::String(kid.into()));
    o.insert("alg".into(), Value::String("Ed25519".into()));
    o.insert("sig".into(), Value::String(B64.encode(sig.to_bytes())));
    serde_json::to_vec(&Value::Object(o)).expect("serialise")
}

#[cfg(test)]
mod tests;
