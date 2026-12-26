//! #44 · Contrato de leitura de db.py e exemplos de Órion na #34.
use osaka_store::{Error, GuildDocument, Store};
use serde_json::{from_slice, from_value, json, to_value, to_vec, Value};

const FIELDS: [&str; 5] = [
    "bot_prefix",
    "atts_prefix",
    "teto_prefix",
    "edge_prefix",
    "gtts_prefix",
];

// Projeção de _guild_prefixes apenas para os textos e nulos destes exemplos.
// O Store expõe bot_prefix e conserva os demais campos na forma original.
fn prefixes(doc: &GuildDocument) -> [&str; 5] {
    let fields = &doc.extra;
    fn text(value: Option<&Value>) -> Option<&str> {
        value.and_then(Value::as_str).filter(|s| !s.is_empty())
    }
    [
        doc.bot_prefix(),
        text(fields.get("atts_prefix")).unwrap_or("%"),
        text(fields.get("teto_prefix")).unwrap_or("'"),
        text(fields.get("edge_prefix")).unwrap_or(","),
        text(
            fields
                .get("gtts_prefix")
                .or_else(|| fields.get("tts_prefix")),
        )
        .unwrap_or("."),
    ]
}

fn check(mut sources: Vec<Value>, expected: &Value, effective: [&str; 5]) {
    let doc = GuildDocument::from_records(sources.clone()).unwrap();
    assert_eq!(prefixes(&doc), effective);
    assert_eq!(to_value(&doc).unwrap(), *expected);
    let id = doc.guild_id;
    let mut store = Store::default();
    assert!(store
        .observe_records(id, sources.clone())
        .unwrap()
        .is_empty());
    assert_eq!(store.voice(id), Ok(&doc));

    store = from_slice(&to_vec(&store).unwrap()).unwrap();
    sources.reverse();
    assert!(store
        .observe_records(id, sources.clone())
        .unwrap()
        .is_empty());
    let read = store.begin_bot_read(id).unwrap();
    let fresh = GuildDocument::from_records(sources).unwrap();
    assert_eq!(fresh, doc);
    store.finish_bot_read(read, fresh).unwrap();
    let reloaded = store.voice(id).unwrap();
    assert_eq!(prefixes(reloaded), effective);
    assert_eq!(to_value(reloaded).unwrap(), *expected);
    assert!(store.pending(id).is_empty());
}

fn both_orders(legacy: Value, typed: Value, mut expected: Value, effective: [&str; 5]) {
    if legacy.get("user_id").is_some() {
        expected["user_id"] = Value::Null;
    }
    check(vec![legacy.clone(), typed.clone()], &expected, effective);
    check(vec![typed, legacy], &expected, effective);
}

fn typed() -> Value {
    json!({
        "guild_id":42,"type":"guild","dashboard_revision":7,
        "dashboard_section_revisions":{"tts":7},"dashboard_changed_sections":["tts"],
        "tts_enabled":true,"tts_last_disabled_revision":3
    })
}

fn preferences(mut legacy: Value) -> Value {
    legacy["tts_defaults"] = json!({
        "voice":"herdada","pitch":"+7Hz","rate":"+0%","language":"pt-BR"
    });
    legacy["tts_prefix"] = json!("?");
    legacy
}

fn legacy_alone(legacy: Value) {
    let mut expected = legacy.clone();
    expected["type"] = json!("guild");
    expected["dashboard_revision"] = json!(0);
    check(vec![legacy.clone()], &expected, ["_", "%", "'", ",", "."]);
    check(
        vec![preferences(legacy)],
        &preferences(expected),
        ["_", "%", "'", ",", "?"],
    );
}

fn alias_and_explicit_null(legacy: Value) {
    for explicit_null in [false, true] {
        let mut source = typed();
        source["bot_prefix"] = json!("!");
        if explicit_null {
            source["gtts_prefix"] = Value::Null;
        }
        let effective = if explicit_null { "." } else { "?" };
        both_orders(
            preferences(legacy.clone()),
            source.clone(),
            preferences(source),
            ["!", "%", "'", ",", effective],
        );
    }
}

fn one_inherited_prefix_at_a_time(mut legacy: Value) {
    // As duas fontes têm revisões diferentes. O aniversário do legado
    // não pode aparecer nos carimbos do tipado.
    legacy["dashboard_revision"] = json!(5);
    legacy["dashboard_section_revisions"] = json!({"birthday":5,"tts":4});
    legacy["dashboard_changed_sections"] = json!(["birthday"]);
    legacy["tts_enabled"] = json!(false);
    legacy["tts_last_disabled_revision"] = json!(4);
    let mut expected = typed();
    let values = ["!", "^", "~", "/", ":"];
    for (field, value) in FIELDS.into_iter().zip(values) {
        expected[field] = json!(value);
        legacy[field] = json!("?");
    }
    for (index, field) in FIELDS.into_iter().enumerate() {
        let mut source = expected.clone();
        source.as_object_mut().unwrap().remove(field);
        let mut merged = expected.clone();
        merged[field] = json!("?");
        let mut effective = values;
        effective[index] = "?";
        both_orders(legacy.clone(), source, merged, effective);
    }
}

fn matrix(legacy: Value) {
    for null_user in [false, true] {
        let mut record = legacy.clone();
        if null_user {
            record["user_id"] = Value::Null;
        }
        legacy_alone(record.clone());
        alias_and_explicit_null(record.clone());
        one_inherited_prefix_at_a_time(record);
    }
}

#[test]
fn omitted_type() {
    matrix(json!({"guild_id":42}));
}

#[test]
fn null_type() {
    matrix(json!({"guild_id":42,"type":null}));
}

#[test]
fn empty_type() {
    matrix(json!({"guild_id":42,"type":""}));
}

#[test]
fn same_record_can_reconfirm_across_readers_after_restart() {
    for mut raw in [
        json!({}),
        json!({"type":null}),
        json!({"type":""}),
        json!({"type":"guild"}),
    ] {
        raw["guild_id"] = json!(42);
        raw["dashboard_revision"] = json!(7);
        raw["dashboard_section_revisions"] = json!({"tts":7});
        raw["dashboard_changed_sections"] = json!(["tts"]);
        raw["tts_enabled"] = json!(true);
        raw["tts_last_disabled_revision"] = json!(3);
        raw["tts_prefix"] = json!("?");
        raw["gtts_prefix"] = Value::Null;
        for null_user in [false, true] {
            if null_user {
                raw["user_id"] = Value::Null;
            }
            let direct: GuildDocument = from_value(raw.clone()).unwrap();
            let id = direct.guild_id;
            let grouped = GuildDocument::from_records([raw.clone()]).unwrap();
            for (initial, fresh) in [(&direct, &grouped), (&grouped, &direct)] {
                let mut store = Store::default();
                store.observe(initial.clone()).unwrap();
                store.require_voice_confirmation(id);
                let mut restored: Store = from_value(to_value(store).unwrap()).unwrap();
                // Remover o nulo reativaria o alias, de "." para "?".
                let mut changed = fresh.clone();
                changed.extra.remove("gtts_prefix");
                assert_eq!(
                    restored.reconfirm_voice(id, changed),
                    Err(Error::InvalidRevision)
                );
                assert_eq!(restored.voice(id), Err(Error::Suspended));
                assert!(restored
                    .reconfirm_voice(id, fresh.clone())
                    .unwrap()
                    .is_empty());
                assert_eq!(restored.voice(id), Ok(initial));
                assert!(restored.pending(id).is_empty());
            }
        }
    }
}
