#![cfg(unix)]
use osaka_release::cogs::{Action, Request, Store, ENTRY};
use std::fs;
use std::os::unix::fs::{symlink, PermissionsExt};
use std::path::{Path, PathBuf};
use tempfile::TempDir;

fn write(dir: &Path, file: &str, data: &str) {
    let file = dir.join(file);
    fs::create_dir_all(file.parent().unwrap()).unwrap();
    fs::write(file, data).unwrap();
}
fn bundle(dir: &Path, name: &str, version: &str) -> PathBuf {
    let root = dir.join("releases").join(name);
    write(&root, ENTRY, "# auxiliary");
    write(
        &root,
        "modules.json",
        r#"{"modules":{"palette":[],"feedback":["palette"],"forms":["feedback"],"tts":[]}}"#,
    );
    for name in ["palette", "feedback", "forms", "tts"] {
        write(&root, &format!("cogs/{name}/__init__.py"), "");
    }
    write(&root, "cogs/palette/ui/helpers.py", version);
    root
}
fn setup() -> (TempDir, Store) {
    let d = tempfile::tempdir().unwrap();
    fs::set_permissions(d.path(), fs::Permissions::from_mode(0o700)).unwrap();
    bundle(d.path(), "a", "alpha");
    bundle(d.path(), "b", "beta");
    let s = Store::open(d.path(), "a").unwrap();
    (d, s)
}

fn apply(name: &str) -> Request {
    Request {
        expected_generation: 0,
        operation_id: "op1".into(),
        change: Action::Apply {
            release: name.into(),
        },
    }
}

#[test]
fn nested_file_and_transitive_dependents_survive_reopen() {
    let (d, mut s) = setup();
    let req = apply("b");
    let pending = s.prepare(req.clone()).unwrap();
    assert_eq!(pending.impact.changed, ["palette".to_string()].into());
    assert_eq!(
        pending.impact.affected,
        ["palette", "feedback", "forms"].map(String::from).into()
    );
    assert_eq!(s.current().name, "a");
    assert!(s.commit(pending).unwrap());
    drop(s);
    let mut s = Store::open(d.path(), "a").unwrap();
    assert!(s.replay(&req).unwrap().is_some());
    let back = s
        .prepare(Request {
            operation_id: "back".into(),
            expected_generation: 1,
            change: Action::Rollback {},
        })
        .unwrap();
    s.commit(back).unwrap();
    assert_eq!(s.current().name, "a");
    drop(s);
    let mut s = Store::open(d.path(), "b").unwrap();
    let redo = s
        .prepare(Request {
            operation_id: "again".into(),
            expected_generation: 2,
            change: Action::Redo {},
        })
        .unwrap();
    s.commit(redo).unwrap();
    assert_eq!(s.current().name, "b");
    assert_eq!(s.generation(), 3);
    assert_eq!(s.replay(&req).unwrap_err(), "stale_generation");
}

#[test]
fn lock_interruption_and_validation_are_fail_closed() {
    let (d, s) = setup();
    assert!(Store::open(d.path(), "a").is_err());
    let _unconfirmed = s.prepare(apply("b")).unwrap();
    write(d.path(), "state.new", "truncated");
    drop(s);
    let mut s = Store::open(d.path(), "b").unwrap();
    assert_eq!(s.current().name, "a");
    let plan = s.prepare(apply("b")).unwrap();
    write(
        d.path(),
        "releases/b/cogs/palette/ui/helpers.py",
        "tampered",
    );
    assert_eq!(s.commit(plan), Err("package_changed"));
    assert_eq!(s.generation(), 0);
    drop(s);
    write(d.path(), "state.json", "{");
    assert!(Store::open(d.path(), "b").is_err());
}

#[test]
fn no_hot_switch_for_unknown_modules_changed_runtime_or_links() {
    let (d, s) = setup();
    for path in [
        "cogs/other/foo.py",
        "cogs/tts/voice.py",
        "db.py",
        "requirements.txt",
        "updater/core/mudancas.sh",
        ENTRY,
    ] {
        let dir = bundle(d.path(), "test", "beta");
        write(&dir, path, "changed");
        assert!(
            matches!(s.prepare(apply("test")), Err("restart_required")),
            "{path}"
        );
        fs::remove_dir_all(dir).unwrap();
    }
    assert!(matches!(s.prepare(apply("../b")), Err("invalid_release")));
    let b = d.path().join("releases/b");
    symlink(d.path(), b.join("cogs/escape")).unwrap();
    assert!(matches!(s.prepare(apply("b")), Err("invalid_path")));
    assert_eq!(s.current().name, "a");
}

#[test]
fn no_implicit_redo_of_modified_bundle_and_no_stale_commit() {
    let (d, mut s) = setup();
    let accepted = s.prepare(apply("b")).unwrap();
    let stale = s.prepare(apply("b")).unwrap();
    s.commit(accepted).unwrap();
    assert_eq!(s.commit(stale), Err("stale_generation"));
    assert!(matches!(s.replay(&apply("x")), Err("operation_conflict")));
    let back = s
        .prepare(Request {
            operation_id: "back".into(),
            expected_generation: 1,
            change: Action::Rollback {},
        })
        .unwrap();
    s.commit(back).unwrap();
    write(
        d.path(),
        "releases/b/cogs/palette/ui/helpers.py",
        "new contents",
    );
    assert!(matches!(
        s.prepare(Request {
            operation_id: "redo".into(),
            expected_generation: 2,
            change: Action::Redo {}
        }),
        Err("package_changed")
    ));
    assert_eq!(s.current().name, "a");
}

#[test]
fn nested_dependency_on_voice_is_not_an_eligible_hot_update() {
    let (d, s) = setup();
    drop(s);
    for release in ["a", "b"] {
        write(
            &d.path().join("releases").join(release),
            "modules.json",
            r#"{"modules":{"palette":[],"tts":["palette"]}}"#,
        );
    }
    fs::remove_file(d.path().join("state.json")).unwrap();
    let s = Store::open(d.path(), "a").unwrap();
    assert!(matches!(s.prepare(apply("b")), Err("restart_required")));
}

#[test]
fn failed_activation_is_remembered_without_changing_the_active_generation() {
    let (d, mut s) = setup();
    let old = s.prepare(apply("b")).unwrap();
    s.reject(apply("b")).unwrap();
    assert_eq!(s.commit(old), Err("already_failed"));
    drop(s);
    let mut s = Store::open(d.path(), "b").unwrap();
    assert!(matches!(s.prepare(apply("b")), Err("already_failed")));
    assert_eq!(s.current().name, "a");
    let mut retry = apply("b");
    retry.operation_id = "op2".into();
    let accepted = s.prepare(retry).unwrap();
    s.commit(accepted).unwrap();
    assert_eq!(s.generation(), 1);
    assert_eq!(s.current().name, "b");
}

#[test]
fn selective_help_requires_a_declared_module_and_exact_paths() {
    for file in [
        "utility/commands/help.py",
        "utility/help_activity.py",
        "utility/help_center.py",
        "shared/help_catalog.json",
        "utility/commands/other.py",
        "shared/config.json",
        ENTRY,
    ] {
        let dir = tempfile::tempdir().unwrap();
        fs::set_permissions(dir.path(), fs::Permissions::from_mode(0o700)).unwrap();
        for label in ["a", "b"] {
            let package = bundle(dir.path(), label, "same");
            write(
                &package,
                "modules.json",
                r#"{"modules":{"feedback":["utility"],"utility":[]}}"#,
            );
            write(&package, "cogs/utility.py", "ok");
            write(&package, file, label);
        }
        let store = Store::open(dir.path(), "a").unwrap();
        assert!(store.verified_release(store.current()).unwrap().1);
        let change = store.prepare(apply("b"));
        if matches!(
            file,
            "utility/commands/other.py" | "shared/config.json" | ENTRY
        ) {
            assert_eq!(change.err(), Some("restart_required"));
        } else {
            let impact = change.unwrap().impact;
            assert_eq!(impact.changed, ["utility".into()].into());
            assert_eq!(
                impact.affected,
                ["feedback".into(), "utility".into()].into()
            );
        }
    }
    let (dir, store) = setup();
    assert!(!store.verified_release(store.current()).unwrap().1);
    write(dir.path(), "releases/b/utility/help_center.py", "new");
    assert_eq!(store.prepare(apply("b")).err(), Some("restart_required"));
}
