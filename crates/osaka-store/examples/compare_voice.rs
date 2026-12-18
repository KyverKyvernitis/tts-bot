//! Executa o recorte de dados dos dois cenários da #31 a partir de voice.json.
//! As contagens medem chamadas e descartes de um consumidor simulado.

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
    let waiting: Vec<_> = initial
        .get("reserved")
        .filter(|v| !v.is_null())
        .into_iter()
        .chain(initial["pending"].as_array().unwrap())
        .cloned()
        .collect();
    let mut discarded = Vec::new();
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
                // A projeção do escritor é só a referência. Reconstruir a
                // leitura com ela esconderia um campo ausente no transporte.
                let mut fields = event.as_object().unwrap().clone();
                for meta in ["at_ms", "seq", "event"] {
                    fields.remove(meta);
                }
                fields.entry("guild_id").or_insert(json!(id));
                let keys = store.observe_records(id, [Value::Object(fields.clone())])?;
                let doc = &history[&event["dashboard_revision"].as_u64().unwrap()];
                let projected = serde_json::to_value(doc)?;
                for (field, value) in fields {
                    assert_eq!(projected[&field], value, "{} / {field}", case.id);
                }
                for key in keys {
                    store.apply(&key, |observed| {
                        *effects.entry(key.section.clone()).or_default() += 1;
                        if key.section != "tts" {
                            return 1;
                        }
                        let before = discarded.len();
                        for item in &waiting {
                            if item["admission_revision"].as_u64().unwrap()
                                < observed.tts_last_disabled_revision
                            {
                                discarded.push(item["id"].clone());
                            }
                        }
                        discarded.len() - before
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
                let count = store.apply(&key, |_| panic!("efeito repetido"))?;
                assert_eq!(
                    count,
                    case.expect["discarded_once"].as_array().unwrap().len()
                );
                store.confirm(&key)?;
            }
            _ => {} // Eventos de fila e de reprodução pertencem a 03B e 03C.
        }
    }
    let doc = store.voice(id)?;
    assert_eq!(case.expect["discarded_once"], json!(discarded));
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
            "discarded_once": discarded, "section_effects": effects,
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
