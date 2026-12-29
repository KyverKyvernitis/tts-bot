use bot::Replay;
use osaka_store::{Error, GuildId};
use serde_json::{json, Value};

fn document(revision: u64, enabled: bool, cut: u64) -> Value {
    json!({
        "guild_id": "1", "type": "guild", "dashboard_revision": revision,
        "dashboard_changed_sections": ["tts"], "dashboard_section_revisions": {"tts":revision},
        "tts_enabled": enabled, "tts_last_disabled_revision": cut
    })
}

fn prepared() -> (Replay, GuildId) {
    let mut lab = Replay::default();
    for event in [
        json!({"op":"observe","guild_id":1,"records":[document(7, true, 0)]}),
        json!({"op":"admit","guild_id":1,"entries":[{"token":1,"group":"a","signature":"a"}]}),
        json!({"op":"reserve","guild_id":1}),
        json!({"op":"prepared","guild_id":1,"token":1}),
    ] {
        assert_eq!(lab.step(event).unwrap()["ok"], true);
    }
    (lab, "1".parse().unwrap())
}

fn start(lab: &mut Replay) -> Value {
    lab.step(json!({"op":"first_frame","guild_id":1,"token":1}))
        .unwrap()
}

#[test]
fn only_a_direct_read_resumes_after_a_contradiction() {
    let (mut lab, id) = prepared();
    let conflict = json!({"op":"observe","guild_id":1,"records":[document(7, false, 7)]});
    assert_eq!(lab.step(conflict).unwrap()["ok"], false);
    let old = json!({"op":"observe","guild_id":1,"records":[document(7, true, 0)]});
    assert_eq!(lab.step(old).unwrap()["ok"], false);
    let fake = json!({"op":"reconfirm","guild_id":1,"records":[document(7, true, 0)]});
    assert!(lab.step(fake).is_err());
    lab.refresh_from(id, |_| Ok(vec![document(7, true, 0)]))
        .unwrap();
    assert_eq!(start(&mut lab)["ok"], false);
    assert_eq!(
        lab.reconfirm_from(id, |_| Err(Error::Unavailable)),
        Err(Error::Unavailable)
    );
    assert_eq!(start(&mut lab)["ok"], false);
    let receipts = lab
        .reconfirm_from(id, |requested| {
            assert_eq!(requested, id);
            Ok(vec![document(7, true, 0)])
        })
        .unwrap();
    assert!(receipts.is_empty());
    assert_eq!(start(&mut lab)["ok"], true);
    assert_eq!(start(&mut lab)["ok"], false);
}

#[test]
fn a_mixed_source_batch_preserves_the_cut_before_recovery() {
    for reverse in [false, true] {
        let (mut lab, id) = prepared();
        let off = document(8, false, 8);
        let mut mixed = vec![json!({"type":"user","guild_id":"1","user_id":5}), off.clone()];
        if reverse {
            mixed.reverse();
        }
        assert!(lab.reconfirm_from(id, |_| Ok(mixed)).is_err());
        assert_eq!(start(&mut lab)["ok"], false);
        assert!(lab
            .reconfirm_from(id, |_| Ok(vec![document(7, true, 0)]))
            .is_err());
        assert_eq!(start(&mut lab)["ok"], false);
        let keys = lab.reconfirm_from(id, |_| Ok(vec![off])).unwrap();
        assert_eq!(keys.len(), 1);
        assert_eq!(keys[0].revision, 8);
        let stale = start(&mut lab);
        assert_eq!(stale["error"], "stale_token");
        assert_eq!(stale["state"]["discarded"], json!([1]));
    }
}
