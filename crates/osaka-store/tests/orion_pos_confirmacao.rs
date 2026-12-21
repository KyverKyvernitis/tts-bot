//! Órion · #42. O cache pode resolver um conflito posterior à confirmação?
use osaka_store::{Error, GuildId, Store};
use serde_json::{from_slice, from_value, json, to_vec};

fn check(source: bool) {
    let g: GuildId = "123456789012345678".parse().unwrap();
    let image = |rev: u64, on: bool| {
        json!({
            "type":"guild","guild_id":g,"dashboard_revision":rev,
            "dashboard_changed_sections":["tts"],"dashboard_section_revisions":{"tts":rev},
            "tts_enabled":on,"tts_last_disabled_revision":if on {9} else {12}
        })
    };
    let current = || from_value(image(12, true)).unwrap();
    let mut old = Store::default();
    old.observe_records(g, [image(11, true)]).unwrap();
    let keys = old.observe_records(g, [image(12, true)]).unwrap();
    assert_eq!(keys.len(), 1);
    let mut s = Store::from_rewritten_snapshot(&to_vec(&old).unwrap()).unwrap();
    assert!(s.reconfirm_voice(g, current()).unwrap().is_empty());
    assert_eq!(s.voice(g), Ok(&current()));

    let conflict = image(12, false);
    let result = if source {
        s.reconfirm_voice(g, from_value(conflict).unwrap())
    } else {
        s.observe_records(g, [conflict])
    };
    assert_eq!(result, Err(Error::InvalidRevision));
    assert_eq!(s.voice(g), Err(Error::Suspended));
    s = from_slice(&to_vec(&s).unwrap()).unwrap();
    let cache = s.observe_records(g, [image(12, true)]);
    let unlocked = s.voice(g).is_ok();
    assert_eq!(s.pending(g), keys);
    assert!(s.reconfirm_voice(g, current()).unwrap().is_empty());
    assert_eq!(s.voice(g), Ok(&current()));
    assert_eq!(s.pending(g), keys);
    assert_eq!((cache, unlocked), (Err(Error::Suspended), false));
}

#[test]
fn conflict_via_reconfirm_voice() {
    check(true);
}

#[test]
fn conflict_via_observe_records() {
    check(false);
}
