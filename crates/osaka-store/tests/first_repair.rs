//! #31. Uma marca de leitura parcial é um indício, até a primeira imagem coerente.
use osaka_store::{Error, GuildId, ReceiptKey, Store};
use serde_json::{from_slice, from_value, json, to_vec, Value};

#[derive(Clone, Copy)]
enum Input {
    Raw,
    Typed,
}
use Input::{Raw, Typed};

impl Input {
    fn read(self, store: &mut Store, id: GuildId, doc: Value) -> Result<Vec<ReceiptKey>, Error> {
        match self {
            Raw => store.observe_records(id, [doc]),
            Typed => store.observe(from_value(doc).unwrap()),
        }
    }
}

fn restart(store: &mut Store) {
    *store = from_slice(&to_vec(store).unwrap()).unwrap();
}

fn ten(id: GuildId, cut: u64) -> Value {
    json!({"type":"guild","guild_id":id,"dashboard_revision":10,
        "dashboard_changed_sections":["birthday","general"],
        "dashboard_section_revisions":{"tts":9,"birthday":10,"general":10},
        "tts_enabled":false,"tts_last_disabled_revision":cut})
}

fn blocked(store: &mut Store, id: GuildId) {
    restart(store);
    assert_eq!(store.voice(id), Err(Error::Suspended));
    assert_eq!(store.get(id).unwrap().dashboard_revision, 7);
    assert!(store.pending(id).is_empty());
}

fn partial(input: Input, cut: u64) -> (Store, GuildId) {
    let id = "123456789012345678".parse().unwrap();
    let mut store = Store::default();
    let seven = json!({"type":"guild","guild_id":id,"dashboard_revision":7,
        "dashboard_section_revisions":{"tts":7},"tts_enabled":true,
        "tts_last_disabled_revision":0});
    assert!(store.observe_records(id, [seven]).unwrap().is_empty());
    let mut image = ten(id, cut);
    image["dashboard_section_revisions"]
        .as_object_mut()
        .unwrap()
        .remove("general");
    assert_eq!(
        input.read(&mut store, id, image),
        Err(Error::InvalidRevision)
    );
    blocked(&mut store, id);
    (store, id)
}

fn repair(input: Input, store: &mut Store, id: GuildId) {
    let keys =
        [("tts", 9), ("birthday", 10), ("general", 10)].map(|(section, revision)| ReceiptKey {
            guild_id: id,
            section: section.into(),
            revision,
        });
    assert_eq!(input.read(store, id, ten(id, 8)), Ok(keys.to_vec()));
    assert_eq!(store.pending(id), keys);
    let doc = store.voice(id).unwrap();
    assert_eq!((doc.dashboard_revision, doc.tts_revision()), (10, 9));
    assert!(!doc.tts_enabled);
    assert_eq!(doc.tts_last_disabled_revision, 8);
    restart(store);
    assert_eq!(input.read(store, id, ten(id, 8)), Ok(vec![]));
    assert_eq!(store.pending(id), keys);
}

#[test]
fn first_complete_read_supersedes_an_unconfirmed_nine() {
    for (source, correction) in [(Raw, Raw), (Typed, Typed), (Raw, Typed), (Typed, Raw)] {
        let (mut store, id) = partial(source, 9);
        repair(correction, &mut store, id);
    }
}

#[test]
fn nine_cannot_replace_eight_without_a_revision_to_reenable() {
    for input in [Raw, Typed] {
        let (mut store, id) = partial(input, 8);
        for _ in 0..2 {
            assert_eq!(
                input.read(&mut store, id, ten(id, 9)),
                Err(Error::InvalidRevision)
            );
            blocked(&mut store, id);
        }
        repair(input, &mut store, id);
    }
}

#[test]
fn repair_must_cover_general_even_if_no_longer_announced() {
    for input in [Raw, Typed] {
        let (mut store, id) = partial(input, 9);
        let mut missing = ten(id, 8);
        missing["dashboard_changed_sections"] = json!(["birthday"]);
        missing["dashboard_section_revisions"]
            .as_object_mut()
            .unwrap()
            .remove("general");
        assert_eq!(
            input.read(&mut store, id, missing),
            Err(Error::InvalidRevision)
        );
        blocked(&mut store, id);
        repair(input, &mut store, id);
    }
}

#[test]
fn confirmed_nine_survives_stale_reads_and_attempted_rewrites() {
    for input in [Raw, Typed] {
        let mut store = Store::default();
        let id = "123456789012345678".parse().unwrap();
        assert!(input.read(&mut store, id, ten(id, 9)).unwrap().is_empty());
        let confirmed = store.voice(id).unwrap().clone();
        let stale = json!({"type":"guild","guild_id":id,"dashboard_revision":9,
            "dashboard_section_revisions":{"tts":9},"tts_enabled":false,
            "tts_last_disabled_revision":8});
        assert_eq!(input.read(&mut store, id, stale), Ok(vec![]));
        assert_eq!(store.voice(id), Ok(&confirmed));
        for revision in [10, 11] {
            let mut rewrite = ten(id, 8);
            rewrite["dashboard_revision"] = json!(revision);
            rewrite["dashboard_section_revisions"]["birthday"] = json!(revision);
            rewrite["dashboard_changed_sections"] = json!(["birthday"]);
            assert_eq!(
                input.read(&mut store, id, rewrite),
                Err(Error::InvalidRevision)
            );
            restart(&mut store);
            assert_eq!(store.get(id), Some(&confirmed));
            assert_eq!(store.voice(id), Err(Error::Suspended));
            assert!(store.pending(id).is_empty());
        }
    }
}

#[test]
fn after_an_empty_cursor_legacy_preferences_load_before_voice_is_ready() {
    for input in [Raw, Typed] {
        let mut store = Store::default();
        let id = "123456789012345678".parse().unwrap();
        assert_eq!(store.observe_records(id, []), Err(Error::InvalidGuildId));
        restart(&mut store);
        assert_eq!(store.voice(id), Err(Error::Suspended));
        assert!(store.get(id).is_none());
        let mut legacy = json!({"guild_id":id,"dashboard_revision":7,
            "dashboard_section_revisions":{"tts":7},"tts_enabled":true});
        assert_eq!(input.read(&mut store, id, legacy.clone()), Ok(vec![]));
        let doc = store.get(id).unwrap();
        assert_eq!((doc.dashboard_revision, doc.tts_revision()), (7, 7));
        assert!(doc.tts_enabled);
        assert_eq!(store.voice(id), Err(Error::Suspended));
        legacy["tts_last_disabled_revision"] = json!(3);
        assert_eq!(input.read(&mut store, id, legacy), Ok(vec![]));
        assert_eq!(store.voice(id).unwrap().tts_last_disabled_revision, 3);
        assert!(store.pending(id).is_empty());
    }
}
