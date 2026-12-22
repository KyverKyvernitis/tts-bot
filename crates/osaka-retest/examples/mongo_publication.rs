//! Lê pela entrada padrão as nove imagens sintéticas exportadas após reinício
//! por dashboard-publication-mongo.test.ts. Não acessa MongoDB nem o Discord.
use osaka_store::{GuildDocument, Store};
use osaka_tts::queue::{GuildQueue, Snapshot};
use serde_json::{json, Value};
use tts_policy::pending::Entry;

fn snapshot(doc: &GuildDocument) -> Snapshot {
    Snapshot {
        revision: doc.dashboard_revision,
        tts_revision: doc.tts_revision(),
        enabled: doc.tts_enabled,
        last_disabled: doc.tts_last_disabled_revision,
    }
}

fn entry(token: u64) -> Entry {
    Entry {
        token,
        group: token.to_string(),
        signature: token.to_string(),
    }
}

fn main() {
    // Mesmo estado final de TTS em "same" e "skip-8", decisões opostas.
    let cases = [
        ("same", true, 0, json!({"tts":9}), 8),
        ("skip-8", true, 8, json!({"tts":9}), 8),
        (
            "birthday-after-cut",
            false,
            8,
            json!({"tts":8,"birthday":9}),
            9,
        ),
        ("repeat-off", false, 8, json!({"tts":9}), 8),
        ("birthday", true, 0, json!({"birthday":8}), 9),
        (
            "mixed",
            false,
            8,
            json!({"tts":8,"general":8,"birthday":8}),
            9,
        ),
        (
            "mixed-on",
            true,
            8,
            json!({"tts":9,"general":8,"birthday":8}),
            9,
        ),
        ("timezone", true, 0, json!({"general":8,"birthday":8}), 8),
        ("welcome", true, 0, json!({"welcome":8,"birthday":8}), 9),
    ];
    let rows: Vec<Value> = serde_json::from_reader(std::io::stdin().lock()).unwrap();
    assert_eq!(rows.len(), cases.len());
    let mut store = Store::default();
    for (i, (name, enabled, cut, stamps, hour)) in cases.into_iter().enumerate() {
        let row = &rows[i];
        let raw = &row["guild"];
        let id = (123456789012345688u64 + i as u64).to_string();
        assert_eq!(row["name"], name);
        assert_eq!(row["hour"], hour, "{name}");
        assert_eq!(raw["guild_id"], id);
        assert_eq!(raw["type"], "guild");
        assert_eq!(raw["bot_prefix"], "!");
        assert_eq!(
            raw["timezone"],
            if stamps.get("general").is_some() {
                "UTC"
            } else {
                "America/Sao_Paulo"
            }
        );
        assert_eq!(raw["dashboard_section_revisions"], stamps, "{name}");
        let revision = stamps
            .as_object()
            .unwrap()
            .values()
            .map(|v| v.as_u64().unwrap())
            .max()
            .unwrap();
        assert_eq!(raw["dashboard_revision"], revision);
        // O bot atual consome a lista do último lote. O leitor Rust também
        // precisa das revisões anteriores que o mapa cumulativo conserva.
        let changed = match name {
            "birthday" | "birthday-after-cut" => json!(["birthday"]),
            "mixed" => json!(["tts", "general", "birthday"]),
            "timezone" => json!(["general", "birthday"]),
            "welcome" => json!(["welcome", "birthday"]),
            _ => json!(["tts"]),
        };
        assert_eq!(raw["dashboard_changed_sections"], changed, "{name}");
        if stamps.get("tts").is_some() {
            assert_eq!(raw["tts_last_disabled_revision"], cut);
        }

        let seven = GuildDocument::from_records([json!({
            "type":"guild","guild_id":id,"dashboard_revision":7,"tts_enabled":true,
            "bot_prefix":"!","timezone":"America/Sao_Paulo"
        })])
        .unwrap();
        let guild = seven.guild_id;
        assert!(store.observe(seven).unwrap().is_empty());
        let mut queue = GuildQueue::new(3).unwrap();
        let initial = snapshot(store.voice(guild).unwrap());
        assert!(
            queue
                .admit(initial, vec![entry(2), entry(3)])
                .unwrap()
                .accepted
        );
        assert_eq!(queue.reserve(), Some(2));
        assert!(queue.prepared(2));

        let keys = store.observe_records(guild, [raw.clone()]).unwrap();
        assert_eq!(keys.len(), stamps.as_object().unwrap().len());
        let state = snapshot(store.voice(guild).unwrap());
        assert_eq!((state.enabled, state.last_disabled), (enabled, cut));
        assert_eq!(queue.try_start(state, 2).unwrap(), cut == 0, "{name}");
        let discarded: &[u64] = if cut == 0 { &[] } else { &[2, 3] };
        assert_eq!(queue.discarded(), discarded, "{name}");
        // A reentrega do documento não pode descartar de novo nem iniciar a reserva antiga.
        assert!(!queue.try_start(state, 2).unwrap());
        assert_eq!(queue.discarded(), discarded, "{name}");
        if cut != 0 && enabled {
            assert!(queue.admit(state, vec![entry(4)]).unwrap().accepted);
            assert_eq!(queue.reserve(), Some(4));
            assert!(queue.prepared(4));
            assert!(queue.try_start(state, 4).unwrap());
        }
        for key in &keys {
            assert_eq!(key.guild_id, guild);
            assert_eq!(stamps[&key.section], key.revision);
            store.apply(key, |_| 1).unwrap();
        }
        // Após perda da confirmação o consumidor não deve repetir o efeito.
        store = serde_json::from_slice(&serde_json::to_vec(&store).unwrap()).unwrap();
        assert_eq!(store.pending(guild), keys);
        assert!(store
            .observe_records(guild, [raw.clone()])
            .unwrap()
            .is_empty());
        for key in &keys {
            assert_eq!(
                store
                    .apply(key, |_| panic!("efeito duplicado em {name}"))
                    .unwrap(),
                1
            );
            store.confirm(key).unwrap();
        }
        assert!(store.pending(guild).is_empty());
        assert_eq!(snapshot(store.voice(guild).unwrap()), state);
        println!(
            "{name} ok | revisão {revision} | corte {cut} | recibos {}",
            keys.len()
        );
    }
}
