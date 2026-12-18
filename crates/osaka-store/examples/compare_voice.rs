//! Executa o recorte de dados dos dois cenários da #31 a partir de voice.json.
//! A contagem mede chamadas ao consumidor simulado, sem manipular a fila.

use osaka_store::{GuildDocument, GuildId, ReceiptKey, Store};
use serde::Deserialize;
use serde_json::{json, Map, Value};
use std::{collections::BTreeMap, error::Error, io};

#[derive(Deserialize)]
struct Suite {
    version: u32,
    guild_id: GuildId,
    control_guild_id: GuildId,
    initial: Map<String, Value>,
    cases: Vec<Case>,
}

#[derive(Deserialize)]
struct Case {
    id: String,
    #[serde(default)]
    initial_overrides: Map<String, Value>,
    events: Vec<Value>,
    expect: Value,
}

fn receipt(event: &Value, guild_id: GuildId) -> ReceiptKey {
    ReceiptKey {
        guild_id,
        section: event["section"].as_str().unwrap().into(),
        revision: event["revision"].as_u64().unwrap(),
    }
}

fn compare(suite: &Suite, case: &Case) -> Result<(), Box<dyn Error>> {
    let id = suite.guild_id;
    let mut initial = suite.initial.clone();
    initial.extend(case.initial_overrides.clone());
    initial.insert("guild_id".into(), json!(id));
    let mut writer = GuildDocument::from_records([Value::Object(initial)])?;
    let mut control = writer.clone();
    control.guild_id = suite.control_guild_id;
    let mut store = Store::default();
    assert!(store.observe(control.clone())?.is_empty());
    assert!(store.observe(writer.clone())?.is_empty());
    let mut history = BTreeMap::from([(writer.dashboard_revision, writer.clone())]);
    let mut effects = BTreeMap::<String, usize>::new();
    let mut events = case.events.iter().collect::<Vec<_>>();
    events.sort_by_key(|e| (e["at_ms"].as_u64().unwrap(), e["seq"].as_u64().unwrap()));
    let losses: Vec<_> = events
        .iter()
        .filter(|e| e["event"] == "lost_receipt")
        .map(|e| receipt(e, id))
        .collect();
    for event in events {
        match event["event"].as_str().unwrap() {
            "write" => {
                let section = event["section"].as_str().unwrap();
                writer = writer.advance(
                    writer.dashboard_revision,
                    section,
                    event["enabled"].as_bool(),
                )?;
                assert_eq!(event["revision"], writer.dashboard_revision);
                history.insert(writer.dashboard_revision, writer.clone());
            }
            "observe" => {
                let doc = &history[&event["dashboard_revision"].as_u64().unwrap()];
                let projected = serde_json::to_value(doc)?;
                for (field, value) in event.as_object().unwrap() {
                    if !matches!(field.as_str(), "at_ms" | "seq" | "event") {
                        assert_eq!(&projected[field], value, "{} / {field}", case.id);
                    }
                }
                for key in store.observe(doc.clone())? {
                    store.apply(&key, |_| {
                        *effects.entry(key.section.clone()).or_default() += 1;
                        1
                    })?;
                    if !losses.contains(&key) {
                        store.confirm(&key)?;
                    }
                }
            }
            "lost_receipt" => {
                store = serde_json::from_slice(&serde_json::to_vec(&store)?)?;
                assert_eq!(store.pending(id), [receipt(event, id)]);
            }
            "redeliver" => {
                let key = receipt(event, id);
                assert_eq!(store.apply(&key, |_| panic!("efeito repetido"))?, 1);
                store.confirm(&key)?;
            }
            _ => {} // Eventos de fila e de reprodução pertencem a 03B e 03C.
        }
    }
    let doc = store.get(id).unwrap();
    assert_eq!(case.expect["revision"], doc.dashboard_revision);
    assert_eq!(case.expect["cut"], doc.tts_last_disabled_revision);
    assert_eq!(store.get(control.guild_id), Some(&control));
    assert!(store.pending(control.guild_id).is_empty());
    assert!(store.pending(id).is_empty());
    let expected = case
        .expect
        .get("section_effects")
        .cloned()
        .unwrap_or(json!({"tts": 1}));
    assert_eq!(json!(effects), expected);
    println!(
        "{}",
        json!({
            "case": case.id, "guild_id": doc.guild_id, "tts_enabled": doc.tts_enabled,
            "dashboard_revision": doc.dashboard_revision,
            "tts_last_disabled_revision": doc.tts_last_disabled_revision,
            "dashboard_section_revisions": doc.dashboard_section_revisions,
            "section_effects": effects,
        })
    );
    Ok(())
}

fn main() -> Result<(), Box<dyn Error>> {
    let suite: Suite = serde_json::from_reader(io::stdin().lock())?;
    assert_eq!(suite.version, 1);
    assert_ne!(suite.guild_id, suite.control_guild_id);
    for id in ["skip-8", "birthday-after-cut"] {
        let case = suite.cases.iter().find(|c| c.id == id).ok_or(id)?;
        compare(&suite, case)?;
    }
    Ok(())
}
