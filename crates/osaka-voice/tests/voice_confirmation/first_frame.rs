//! #32 / #44. A primeira imagem pode fornecer preferências antes de
//! confirmar se a voz tem autorização para consumir o primeiro quadro.
use super::{entry, ready, B};
use osaka_store::{Error, GuildDocument, GuildId};
use osaka_voice::VoiceConsumer;
use serde_json::{json, Value};

fn guild() -> GuildId {
    "411".parse().unwrap()
}

fn stamped(mut record: Value, revision: u64) -> Value {
    record["dashboard_revision"] = json!(revision);
    record["dashboard_section_revisions"] = json!({"tts":revision});
    record
}

fn play_once(voice: &mut VoiceConsumer) {
    let id = guild();
    assert!(voice.admit(id, vec![entry(B)]).unwrap().accepted);
    let b = ready(voice, id, B);
    assert_eq!(voice.queue(id).unwrap().current(), None);
    assert_eq!(voice.try_start(&b), Ok(true));
    assert_eq!(voice.queue(id).unwrap().current(), Some(B));
    assert_eq!(voice.try_start(&b), Ok(false));
    assert!(voice.finish(&b));
    assert!(voice.queue(id).unwrap().discarded().is_empty());
}

fn blocked(voice: &mut VoiceConsumer, record: Value) {
    let id = guild();
    let read = voice.observe_records(id, [record]);
    let admitted = voice.admit(id, vec![entry(B)]).map(|r| r.accepted);
    // Se houver regressão na admissão, sondar também o primeiro quadro
    // antes das asserções para distinguir uma reserva de uma partida.
    let start = voice.reserve(id).map(|b| {
        assert_eq!(b.token(), B);
        assert!(voice.prepared(&b));
        voice.try_start(&b)
    });
    assert_eq!(start, None, "leitura={read:?}, admissão={admitted:?}");
    assert_eq!(admitted, Err(Error::Suspended));
    assert_eq!(voice.store().voice(id), Err(Error::Suspended));
    assert!(read.is_err());
    assert!(voice.queue(id).is_none());
    assert!(voice.store().pending(id).is_empty());
}

// Nos testes de recuperação, verificar a preferência que será completada.
// A recusa da fala na primeira leitura é exercitada separadamente em blocked.
fn with_preferences(record: &Value) -> VoiceConsumer {
    let id = guild();
    let mut voice = VoiceConsumer::new(4).unwrap();
    let initial = voice.observe_records(id, [record.clone()]);
    let expected = GuildDocument::from_records([record.clone()]).unwrap();
    assert_eq!(
        voice.store().get(id),
        Some(&expected),
        "leitura={initial:?}"
    );
    assert!(voice.store().pending(id).is_empty());
    voice
}

fn complete(mut record: Value, cut: u64, from_source: bool) {
    let id = guild();
    let mut voice = with_preferences(&record);
    record["tts_last_disabled_revision"] = json!(cut);
    let repaired = if from_source {
        voice.reconfirm_voice(id, |requested| {
            assert_eq!(requested, id);
            GuildDocument::from_records([record])
        })
    } else {
        voice.observe_records(id, [record])
    };
    assert_eq!(repaired, Ok(vec![]));
    let confirmed = voice.store().voice(id).unwrap();
    assert_eq!(confirmed.tts_revision(), 7);
    assert_eq!(json!(confirmed)["tts_last_disabled_revision"], cut);
    assert!(voice.store().pending(id).is_empty());
    play_once(&mut voice);
}

// Cada formato tem seu próprio resultado, inclusive quando a base ainda
// permite a partida nos quatro casos ou rejeita o reparo na mesma revisão.
macro_rules! server {
    ($name:ident, $fields:expr) => {
        mod $name {
            use super::*;

            fn record() -> Value {
                let mut record = $fields;
                record["guild_id"] = json!(411);
                record["tts_enabled"] = json!(true);
                record["bot_prefix"] = json!("?");
                record
            }

            #[test]
            fn missing_cut_keeps_preferences_but_prevents_the_first_frame() {
                let mut voice = VoiceConsumer::new(4).unwrap();
                let first = stamped(record(), 7);
                blocked(&mut voice, first.clone());
                let expected = GuildDocument::from_records([first]).unwrap();
                assert_eq!(voice.store().get(guild()), Some(&expected));
                let cached = json!(voice.store().get(guild()).unwrap());
                assert!(cached.get("tts_last_disabled_revision").is_none());
            }

            #[test]
            fn announced_change_still_requires_the_cut() {
                let mut first = stamped(record(), 7);
                first["dashboard_changed_sections"] = json!(["tts"]);
                blocked(&mut VoiceConsumer::new(4).unwrap(), first);
            }

            #[test]
            fn an_earlier_zero_cannot_authorize_revision_seven() {
                let mut voice = VoiceConsumer::new(4).unwrap();
                let mut old = stamped(record(), 6);
                old["tts_last_disabled_revision"] = json!(0);
                assert_eq!(voice.observe_records(guild(), [old]), Ok(vec![]));
                blocked(&mut voice, stamped(record(), 7));
                assert_eq!(voice.store().get(guild()).unwrap().tts_revision(), 6);
            }

            #[test]
            fn reread_zero() {
                complete(stamped(record(), 7), 0, false);
            }

            #[test]
            fn reread_historical_cut() {
                complete(stamped(record(), 7), 3, false);
            }

            #[test]
            fn reconfirm_zero() {
                complete(stamped(record(), 7), 0, true);
            }

            #[test]
            fn reconfirm_historical_cut() {
                complete(stamped(record(), 7), 3, true);
            }

            #[test]
            fn a_complete_next_revision_allows_new_speech() {
                let mut voice = with_preferences(&stamped(record(), 7));
                let mut next = stamped(record(), 8);
                next["tts_last_disabled_revision"] = json!(0);
                let keys = voice.observe_records(guild(), [next]).unwrap();
                assert_eq!(keys.len(), 1);
                assert_eq!(keys[0].section, "tts");
                assert_eq!(keys[0].revision, 8);
                play_once(&mut voice);
            }

            #[test]
            fn a_complete_first_read_allows_one_start() {
                for cut in [0, 3] {
                    let mut voice = VoiceConsumer::new(4).unwrap();
                    let mut first = stamped(record(), 7);
                    first["tts_last_disabled_revision"] = json!(cut);
                    assert_eq!(voice.observe_records(guild(), [first]), Ok(vec![]));
                    play_once(&mut voice);
                }
            }

            #[test]
            fn legacy_without_a_positive_tts_stamp_still_plays() {
                let mut birthday = record();
                birthday["dashboard_revision"] = json!(7);
                birthday["dashboard_section_revisions"] = json!({"birthday":7});
                for first in [record(), stamped(record(), 0), birthday] {
                    let mut voice = VoiceConsumer::new(4).unwrap();
                    assert_eq!(voice.observe_records(guild(), [first]), Ok(vec![]));
                    play_once(&mut voice);
                }
            }
        }
    };
}

server!(typed, json!({"type":"guild"}));
server!(missing_type, json!({}));
server!(null_type, json!({"type":null}));
server!(empty_type, json!({"type":""}));
