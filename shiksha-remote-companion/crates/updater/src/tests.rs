use super::*;
use ed25519_dalek::SigningKey;
use serde_json::json;

const NOW: u64 = 1_800_000_000;

fn key(seed: u8) -> SigningKey {
    SigningKey::from_bytes(&[seed; 32])
}

fn trust() -> Trust {
    Trust::from_raw([("rel-1".to_string(), key(7).verifying_key().to_bytes())])
}

fn installed() -> Installed {
    Installed {
        version: Version(0, 2, 0),
        sequence: 10,
        channel: "pilot".into(),
        os: Os::Windows,
        arch: Arch::X64,
        server_protocol: 1,
        allow_unsigned_artifact: false,
    }
}

const BODY: &[u8] = b"pretend installer bytes";

fn manifest() -> Value {
    json!({
        "schema": 1, "product": PRODUCT, "channel": "pilot",
        "version": "0.3.0", "sequence": 11, "os": "windows", "arch": "x64",
        "artifact": {
            "name": "ShikshaRemoteSetup-0.3.0-x64.exe",
            "url": "https://downloads.example/ShikshaRemoteSetup-0.3.0-x64.exe",
            "size": BODY.len(),
            "sha256": hex(&Sha256::digest(BODY)),
        },
        "min_protocol": 1, "issued_at": NOW - 60, "expires_at": NOW + 30 * 86400,
        "recovery": false, "authenticode": "signed",
    })
}

fn signed(m: &Value) -> (Vec<u8>, Vec<u8>) {
    let bytes = serde_json::to_vec(m).unwrap();
    let sig = sign(&bytes, "rel-1", &key(7));
    (bytes, sig)
}

fn check(m: &Value) -> Result<Update, Reject> {
    let (b, s) = signed(m);
    verify_manifest(&b, &s, &trust(), &installed(), NOW)
}

fn with(f: impl FnOnce(&mut Value)) -> Value {
    let mut m = manifest();
    f(&mut m);
    m
}

#[test]
fn a_good_manifest_is_accepted() {
    let u = check(&manifest()).unwrap();
    assert_eq!(u.version, Version(0, 3, 0));
    assert_eq!(u.sequence, 11);
    assert!(u.authenticode_signed);
}

#[test]
fn a_tampered_manifest_is_rejected() {
    let (mut b, s) = signed(&manifest());
    // Point the download somewhere else after signing.
    let text = String::from_utf8(b.clone()).unwrap().replace("downloads.example", "evil.example!");
    b = text.into_bytes();
    assert_eq!(verify_manifest(&b, &s, &trust(), &installed(), NOW), Err(Reject::BadSignature));
}

#[test]
fn a_manifest_signed_by_another_key_is_rejected() {
    let b = serde_json::to_vec(&manifest()).unwrap();
    let s = sign(&b, "rel-1", &key(8)); // right kid, wrong key
    assert_eq!(verify_manifest(&b, &s, &trust(), &installed(), NOW), Err(Reject::BadSignature));
    let s = sign(&b, "rel-9", &key(7)); // unpinned kid
    assert_eq!(verify_manifest(&b, &s, &trust(), &installed(), NOW), Err(Reject::UnknownKey));
}

#[test]
fn with_no_pinned_key_every_update_is_refused() {
    let (b, s) = signed(&manifest());
    assert_eq!(
        verify_manifest(&b, &s, &Trust::pinned(), &installed(), NOW),
        Err(Reject::UnknownKey),
        "the production key list is empty until the owner makes the offline key"
    );
}

#[test]
fn an_old_manifest_cannot_be_replayed() {
    assert_eq!(check(&with(|m| m["sequence"] = json!(10))), Err(Reject::Rollback));
    assert_eq!(check(&with(|m| m["sequence"] = json!(3))), Err(Reject::Rollback));
}

#[test]
fn going_back_needs_an_explicit_signed_recovery_release() {
    let older = with(|m| m["version"] = json!("0.1.9"));
    assert_eq!(check(&older), Err(Reject::Downgrade));
    let recovery = with(|m| {
        m["version"] = json!("0.1.9");
        m["recovery"] = json!(true);
    });
    assert!(check(&recovery).unwrap().recovery);
    // …and even a recovery release must move the sequence forward.
    let replayed = with(|m| {
        m["version"] = json!("0.1.9");
        m["recovery"] = json!(true);
        m["sequence"] = json!(10);
    });
    assert_eq!(check(&replayed), Err(Reject::Rollback));
}

#[test]
fn an_expired_or_future_or_overlong_manifest_is_rejected() {
    assert_eq!(check(&with(|m| m["expires_at"] = json!(NOW))), Err(Reject::Expired));
    assert_eq!(
        check(&with(|m| {
            m["issued_at"] = json!(NOW + 3600);
            m["expires_at"] = json!(NOW + 7200);
        })),
        Err(Reject::NotYetValid)
    );
    assert_eq!(
        check(&with(|m| m["expires_at"] = json!(NOW + 400 * 86400))),
        Err(Reject::ValidityTooLong)
    );
}

#[test]
fn a_wrong_platform_or_channel_or_product_is_rejected() {
    assert_eq!(check(&with(|m| m["os"] = json!("macos"))), Err(Reject::WrongPlatform));
    assert_eq!(check(&with(|m| m["arch"] = json!("arm64"))), Err(Reject::WrongPlatform));
    assert_eq!(check(&with(|m| m["channel"] = json!("beta"))), Err(Reject::WrongChannel));
    assert_eq!(check(&with(|m| m["product"] = json!("other"))), Err(Reject::WrongProduct));
}

#[test]
fn a_release_needing_a_newer_server_is_rejected() {
    assert_eq!(check(&with(|m| m["min_protocol"] = json!(2))), Err(Reject::ProtocolTooNew));
}

#[test]
fn an_unsigned_installer_is_refused_unless_this_is_a_pilot_build() {
    let unsigned = with(|m| m["authenticode"] = json!("unsigned"));
    assert_eq!(check(&unsigned), Err(Reject::UnsignedArtifact));
    let (b, s) = signed(&unsigned);
    let pilot = Installed { allow_unsigned_artifact: true, ..installed() };
    assert!(!verify_manifest(&b, &s, &trust(), &pilot, NOW).unwrap().authenticode_signed);
}

#[test]
fn unknown_fields_and_bad_shapes_are_refused() {
    assert!(matches!(check(&with(|m| m["run_after"] = json!("cmd.exe"))), Err(Reject::UnknownField(_))));
    assert!(matches!(
        check(&with(|m| m["artifact"]["args"] = json!("/S"))),
        Err(Reject::UnknownField(_))
    ));
    assert_eq!(check(&with(|m| m["version"] = json!("1.2"))), Err(Reject::Malformed("version")));
    assert_eq!(check(&with(|m| m["version"] = json!("1.02.3"))), Err(Reject::Malformed("version")));
    assert_eq!(check(&with(|m| m["sequence"] = json!(-1))), Err(Reject::Malformed("sequence")));
    assert_eq!(check(&with(|m| m["sequence"] = json!(11.5))), Err(Reject::Malformed("sequence")));
    let upper = with(|m| m["artifact"]["sha256"] = json!(hex(&Sha256::digest(BODY)).to_uppercase()));
    assert_eq!(check(&upper), Err(Reject::Malformed("sha256")));
}

#[test]
fn the_installer_url_and_name_are_constrained() {
    assert_eq!(
        check(&with(|m| m["artifact"]["url"] = json!("http://downloads.example/x.exe"))),
        Err(Reject::Malformed("url"))
    );
    for bad in ["../evil.exe", "setup.bat", "a b.exe", ".hidden.exe", "x.exe;calc"] {
        assert_eq!(
            check(&with(|m| m["artifact"]["name"] = json!(bad))),
            Err(Reject::BadArtifactName),
            "{bad}"
        );
    }
    assert_eq!(
        check(&with(|m| m["artifact"]["size"] = json!(MAX_ARTIFACT_BYTES + 1))),
        Err(Reject::ArtifactTooLarge)
    );
}

#[test]
fn a_matching_download_is_staged_under_its_final_name() {
    let dir = tempfile::tempdir().unwrap();
    let u = check(&manifest()).unwrap();
    let path = stage_artifact(dir.path(), BODY, &u).unwrap();
    assert_eq!(fs::read(&path).unwrap(), BODY);
    assert!(path.file_name().unwrap().to_str().unwrap().starts_with("11-"));
    assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1, "no partial left behind");
}

#[test]
fn a_tampered_or_truncated_or_padded_download_never_becomes_runnable() {
    let dir = tempfile::tempdir().unwrap();
    let u = check(&manifest()).unwrap();
    let mut evil = BODY.to_vec();
    evil[0] ^= 1;
    assert_eq!(stage_artifact(dir.path(), &evil[..], &u), Err(Reject::ArtifactHashMismatch));
    assert_eq!(stage_artifact(dir.path(), &BODY[..5], &u), Err(Reject::ArtifactSizeMismatch));
    let padded = [BODY, b"more"].concat();
    assert_eq!(stage_artifact(dir.path(), &padded[..], &u), Err(Reject::ArtifactSizeMismatch));
    assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 0, "nothing staged, nothing partial");
}

#[test]
fn nothing_installs_while_sharing_or_under_control() {
    assert!(may_install(Activity::default()).is_ok());
    assert_eq!(
        may_install(Activity { sharing: true, control_active: false }),
        Err(Reject::ControlOrSharingActive)
    );
    assert_eq!(
        may_install(Activity { sharing: false, control_active: true }),
        Err(Reject::ControlOrSharingActive)
    );
}

#[test]
fn an_endless_download_is_cut_off_at_the_signed_size() {
    /// Never ends; counts what it hands out.
    struct Endless(u64);
    impl std::io::Read for Endless {
        fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
            if self.0 > 64 * 1024 * 1024 {
                panic!("kept reading far past the manifest's size: the disk would fill");
            }
            buf.fill(0);
            self.0 += buf.len() as u64;
            Ok(buf.len())
        }
    }
    let dir = tempfile::tempdir().unwrap();
    let u = check(&manifest()).unwrap();
    let mut body = Endless(0);
    assert_eq!(stage_artifact(dir.path(), &mut body, &u), Err(Reject::ArtifactSizeMismatch));
    assert!(body.0 <= u.artifact.size + 64 * 1024, "stopped within one buffer of the size");
}
