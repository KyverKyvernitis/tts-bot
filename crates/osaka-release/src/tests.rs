use super::*;
use tempfile::{tempdir, TempDir};

const GNU: &str = "x86_64-unknown-linux-gnu";
const ANDROID: &str = "aarch64-linux-android";
const ARM_GNU: &str = "aarch64-unknown-linux-gnu";

fn artifact(dir: &Path, name: &str, marker: u8, machine: u16, size: usize) -> Artifact {
    let mut data = vec![0; size];
    data[..6].copy_from_slice(b"\x7fELF\x02\x01");
    data[16] = 3;
    data[18..20].copy_from_slice(&machine.to_le_bytes());
    data[64..].fill(marker);
    fs::write(dir.join(name), &data).unwrap();
    Artifact {
        bytes: size as u64,
        name: name.into(),
        file: name.into(),
        sha256: hash(&data),
    }
}

fn write(dir: &Path, manifest: &Manifest) -> String {
    let data = serde_json::to_vec_pretty(manifest).unwrap();
    fs::write(dir.join("manifest.json"), &data).unwrap();
    hash(&data)
}

fn fixture(target: &str) -> (TempDir, Vec<String>) {
    let lab = tempdir().unwrap();
    let mut args = vec![target.into()];
    for label in ["B", "A"] {
        let dir = lab.path().join(label);
        fs::create_dir(&dir).unwrap();
        let machine = if target == GNU { 62 } else { 183 };
        let worker = artifact(&dir, "tts-worker", label.as_bytes()[0], machine, 96);
        let manifest = Manifest {
            artifacts: vec![worker],
            schema: SCHEMA.into(),
            target: target.into(),
            version: "0.1.0".into(),
        };
        args.push(dir.to_str().unwrap().to_owned());
        args.push(write(&dir, &manifest));
    }
    (lab, args)
}

fn change(args: &mut [String], edit: impl FnOnce(&Path, &mut Manifest)) {
    let dir = Path::new(&args[1]);
    let mut manifest = package(dir, &args[2], &args[0]).unwrap();
    edit(dir, &mut manifest);
    args[2] = write(dir, &manifest);
}

#[test]
fn same_version_distinct_builds_match_python_identity() {
    let (_lab, args) = fixture(GNU);
    let report = audit(&args).unwrap();
    assert_eq!(
        report["previous"]["release"],
        "fa1817a66706336b97012342f8a9cc132b31ce47c99a6c7f63b618c148ec08eb"
    );
    assert_ne!(report["current"]["release"], report["previous"]["release"]);
    assert_eq!(report["snapshot_verified"], false);
    assert_eq!(report["running_process_verified"], false);
    assert!(report["restart_required"].is_null());
}

#[test]
fn rejects_relabelled_identical_worker_and_changed_roles() {
    let (_lab, mut args) = fixture(GNU);
    change(&mut args, |dir, m| {
        m.artifacts[0] = artifact(dir, "tts-worker", b'A', 62, 96);
        m.version = "0.2.0".into();
    });
    assert_eq!(audit(&args), Err("identical_payload"));
    change(&mut args, |dir, m| {
        m.artifacts
            .push(artifact(dir, "tts-worldline-native", b'B', 62, 96));
    });
    assert_eq!(audit(&args), Err("different_roles"));
}

#[test]
fn checks_both_pins_before_trusting_their_manifests() {
    for index in [2, 4] {
        let (_lab, mut args) = fixture(GNU);
        args[index] = "0".repeat(64);
        assert_eq!(audit(&args), Err("manifest_hash"));
    }
}

#[test]
fn verifies_stream_tail_and_catches_damaged_backup() {
    let (lab, mut args) = fixture(GNU);
    change(&mut args, |dir, m| {
        m.artifacts[0] = artifact(dir, "tts-worker", b'B', 62, 131_141);
    });
    assert!(audit(&args).is_ok());
    artifact(&lab.path().join("A"), "tts-worker", b'X', 62, 96);
    assert_eq!(audit(&args), Err("artifact_hash"));
    artifact(&lab.path().join("A"), "tts-worker", b'A', 62, 96);
    artifact(&lab.path().join("B"), "tts-worker", b'B', 62, 131_140);
    assert_eq!(audit(&args), Err("short_file"));
}

#[test]
fn equal_machine_numbers_do_not_override_declared_targets() {
    let (_lab, mut args) = fixture(ANDROID);
    assert!(audit(&args).is_ok());
    args[0] = ARM_GNU.into();
    assert_eq!(audit(&args), Err("schema_or_target"));
    let (_lab, mut args) = fixture(ARM_GNU);
    assert!(audit(&args).is_ok());
    change(&mut args, |dir, m| {
        m.artifacts[0] = artifact(dir, "tts-worker", b'B', 62, 96);
    });
    assert_eq!(audit(&args), Err("wrong_elf"));
}

#[test]
fn rejects_helper_on_android_duplicate_names_and_oversized_declarations() {
    for mode in ["helper", "duplicate", "size", "path"] {
        let (_lab, mut args) = fixture(ANDROID);
        change(&mut args, |dir, m| match mode {
            "helper" => m
                .artifacts
                .push(artifact(dir, "tts-worldline-native", b'X', 183, 96)),
            "duplicate" => m.artifacts.push(artifact(dir, "tts-worker", b'B', 183, 96)),
            "size" => m.artifacts[0].bytes = MAX_FILE + 1,
            _ => m.artifacts[0].file = "../A/tts-worker".into(),
        });
        assert!(audit(&args).is_err(), "{mode}");
    }
}

#[test]
fn rejects_remote_sources_and_invalid_metadata_even_with_matching_pin() {
    let (_lab, mut args) = fixture(GNU);
    change(&mut args, |_, m| m.version = "v1/../".into());
    assert_eq!(audit(&args), Err("invalid_version"));
    let (_lab, mut args) = fixture(GNU);
    let path = Path::new(&args[1]).join("manifest.json");
    let mut value: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    value["artifacts"][0]["url"] = json!("https://example.invalid/tts-worker");
    let data = serde_json::to_vec(&value).unwrap();
    fs::write(&path, &data).unwrap();
    args[2] = hash(&data);
    assert_eq!(audit(&args), Err("invalid_manifest"));
    fs::write(&path, vec![0; MAX_JSON as usize + 1]).unwrap();
    assert_eq!(audit(&args), Err("invalid_file"));
}

#[cfg(unix)]
mod snapshots {
    use super::*;
    use std::os::unix::fs::symlink;

    fn installed() -> (TempDir, Vec<String>) {
        let (lab, mut args) = fixture(GNU);
        let root = lab.path().join("runtime");
        fs::create_dir_all(root.join("releases")).unwrap();
        let pair = audit(&args).unwrap();
        for (key, source) in [("current", 1), ("previous", 3)] {
            let id = pair[key]["release"].as_str().unwrap();
            let relative = format!("releases/{id}");
            let dest = root.join(&relative);
            fs::create_dir(&dest).unwrap();
            let dir = Path::new(&args[source]);
            fs::copy(dir.join("tts-worker"), dest.join("tts-worker")).unwrap();
            let manifest = package(dir, &args[source + 1], GNU).unwrap();
            let canonical = serde_json::to_vec(&manifest).unwrap();
            fs::write(dest.join("manifest.json"), canonical).unwrap();
            symlink(relative, root.join(key)).unwrap();
        }
        status(&root, &pair["current"]["release"]);
        args.push(root.to_str().unwrap().to_owned());
        (lab, args)
    }

    fn status(root: &Path, id: &Value) {
        let data = json!({
            "ok": true, "schema": SCHEMA, "release": id, "version": "0.1.0",
            "target": GNU, "health": {"worker_health": "ready"}, "restart_required": true
        });
        fs::write(root.join("status.json"), data.to_string()).unwrap();
    }

    #[test]
    fn stale_status_after_journal_removal_is_not_success() {
        let (_lab, args) = installed();
        let root = Path::new(&args[5]);
        let pair = audit(&args).unwrap();
        assert_eq!(pair["restart_required"], true);
        assert_eq!(pair["running_process_verified"], false);
        status(root, &pair["previous"]["release"]);
        assert_eq!(audit(&args), Err("status_mismatch"));
        assert_eq!(audit(&args), Err("status_mismatch"));
        status(root, &pair["current"]["release"]);
        assert_eq!(audit(&args).unwrap(), pair);
    }

    #[test]
    fn unfinished_journal_and_stale_pointers_are_rejected() {
        let (_lab, args) = installed();
        let root = Path::new(&args[5]);
        let journal = root.join("transaction.json");
        fs::write(&journal, "{}").unwrap();
        assert_eq!(audit(&args), Err("journal_unresolved"));
        assert!(journal.exists());
        fs::remove_file(journal).unwrap();
        fs::remove_file(root.join("previous")).unwrap();
        symlink("current", root.join("previous")).unwrap();
        assert_eq!(audit(&args), Err("wrong_pointer"));
    }

    #[test]
    fn verifies_restored_pair_without_rebuilding_and_detects_corruption() {
        let (_lab, mut args) = installed();
        let root = Path::new(&args[5]).to_owned();
        let before = audit(&args).unwrap();
        let current = root.join("current");
        let previous = root.join("previous");
        let a = fs::read_link(&previous).unwrap();
        let b = fs::read_link(&current).unwrap();
        fs::remove_file(&current).unwrap();
        fs::remove_file(&previous).unwrap();
        symlink(&a, &current).unwrap();
        symlink(&b, &previous).unwrap();
        args.swap(1, 3);
        args.swap(2, 4);
        assert_eq!(audit(&args), Err("status_mismatch"));
        status(&root, &before["previous"]["release"]);
        let after = audit(&args).unwrap();
        assert_eq!(after["current"], before["previous"]);
        assert_eq!(after["previous"], before["current"]);
        artifact(&root.join(b), "tts-worker", b'X', 62, 96);
        assert_eq!(audit(&args), Err("artifact_hash"));
    }

    #[test]
    fn refuses_symlink_even_when_its_bytes_would_match() {
        let (lab, args) = installed();
        let file = lab.path().join("A/tts-worker");
        let copy = lab.path().join("copy");
        fs::rename(&file, &copy).unwrap();
        symlink(copy, file).unwrap();
        assert_eq!(audit(&args), Err("invalid_file"));
    }
}
