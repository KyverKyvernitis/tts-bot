//! #45. Se a leitura falhar, o lote bruto ainda pode conter evidência de corte.
use guild_source::{observe, reconfirm, refresh, Source};
use osaka_store::{Error, GuildId, ReceiptKey};
use osaka_voice::{Reservation, VoiceConsumer};
use serde_json::{json, Value};
use tts_policy::pending::Entry;

const A: u64 = 9_007_199_254_740_993;
const B: u64 = A - 1;

fn id(n: u64) -> GuildId {
    n.to_string().parse().unwrap()
}

fn image(guild: u64, revision: u64, enabled: bool, cut: u64) -> Value {
    json!({"guild_id":guild, "type":"guild", "dashboard_revision":revision,
        "dashboard_section_revisions":{"tts":revision},"dashboard_changed_sections":["tts"],
        "tts_enabled":enabled,"tts_last_disabled_revision":cut})
}

fn active_seven() -> Value {
    image(A, 7, true, 0)
}

// Resposta de uso único. Nem um acerto de cache nem uma segunda consulta
// podem esconder a falha que o cenário entrega à chamada.
struct Once(Option<Result<Vec<Value>, Error>>);

impl Source for Once {
    fn fetch(&mut self, requested: GuildId) -> Result<Vec<Value>, Error> {
        assert_eq!(requested, id(A));
        self.0.take().expect("consulta repetida")
    }
}

#[derive(Clone, Copy)]
enum Read {
    Observe,
    Refresh,
    Reconfirm,
}

use Read::{Observe, Reconfirm, Refresh};
const PATHS: [Read; 3] = [Observe, Refresh, Reconfirm];

fn read(
    voice: &mut VoiceConsumer,
    path: Read,
    result: Result<Vec<Value>, Error>,
) -> Result<Vec<ReceiptKey>, Error> {
    let mut source = Once(Some(result));
    let answer = match path {
        Observe => observe(voice, id(A), &mut source),
        Refresh => refresh(voice, id(A), &mut source).map(|()| vec![]),
        Reconfirm => reconfirm(voice, id(A), &mut source),
    };
    assert!(source.0.is_none(), "faltou consultar a fonte");
    answer
}

fn prepared() -> (VoiceConsumer, Reservation) {
    let mut voice = VoiceConsumer::new(3).unwrap();
    voice.observe_records(id(A), [active_seven()]).unwrap();
    voice
        .observe_records(id(B), [image(B, 7, true, 0)])
        .unwrap();
    let entries = [2, 3]
        .into_iter()
        .map(|token| Entry {
            token,
            group: token.to_string(),
            signature: token.to_string(),
        })
        .collect();
    assert!(voice.admit(id(A), entries).unwrap().accepted);
    let b = voice.reserve(id(A)).unwrap();
    assert!(voice.prepared(&b));
    (voice, b)
}

fn blocked(voice: &mut VoiceConsumer, b: &Reservation) {
    assert_eq!(voice.try_start(b), Err(Error::Suspended));
    assert_eq!(voice.store().get(id(A)).unwrap().dashboard_revision, 7);
    assert_eq!(voice.store().voice(id(B)).unwrap().dashboard_revision, 7);
    assert!(voice.store().pending(id(A)).is_empty());
    assert!(voice.queue(id(A)).unwrap().discarded().is_empty());
}

#[test]
fn rejected_batches_preserve_a_local_cut_in_both_orders() {
    let profile = json!({"guild_id":A,"type":"user","user_id":3,"dashboard_revision":99});
    let mut disguised = image(B, 99, false, 99);
    disguised["user_id"] = json!(3);
    for path in PATHS {
        // Mesmo um lote que falha no primeiro item por NotGuild, identidade
        // ambígua ou formato inválido precisa conservar o corte local em 8.
        for other in [
            profile.clone(),
            disguised.clone(),
            image(B, 99, false, 99),
            active_seven(),
            Value::Null,
        ] {
            for enabled in [json!(false), Value::Null] {
                let mut off = image(A, 8, false, 8);
                off["tts_enabled"] = enabled;
                for batch in [vec![other.clone(), off.clone()], vec![off, other.clone()]] {
                    let (mut voice, b) = prepared();
                    assert!(read(&mut voice, path, Ok(batch)).is_err());
                    blocked(&mut voice, &b);
                    for wrong in [active_seven(), image(A, 9, true, 0)] {
                        assert!(read(&mut voice, Reconfirm, Ok(vec![wrong])).is_err());
                        blocked(&mut voice, &b);
                    }
                    let keys = read(&mut voice, Reconfirm, Ok(vec![image(A, 9, true, 8)])).unwrap();
                    assert_eq!(keys.len(), 1);
                    assert_eq!((keys[0].section.as_str(), keys[0].revision), ("tts", 9));
                    assert_eq!(voice.try_start(&b), Ok(false));
                    assert_eq!(voice.deliver(&keys[0]), Ok(2));
                    voice.confirm(&keys[0]).unwrap();
                    assert_eq!(voice.deliver(&keys[0]), Ok(2));
                    assert_eq!(voice.queue(id(A)).unwrap().discarded(), [2, 3]);
                }
            }
        }
    }
}

#[test]
fn an_unreadable_revision_requires_the_source_without_inventing_a_floor() {
    for path in PATHS {
        for bad in [Value::Null, json!("8"), json!([8])] {
            let mut hint = image(A, 8, false, 8);
            hint["dashboard_revision"] = bad.clone();
            let mut legacy = hint.clone();
            legacy["type"] = Value::Null;
            let typed = json!({"guild_id":A,"type":"guild","dashboard_revision":bad});
            for batch in [
                vec![hint],
                vec![typed.clone(), legacy.clone()],
                vec![legacy, typed],
            ] {
                let (mut voice, b) = prepared();
                assert!(read(&mut voice, path, Ok(batch)).is_err());
                blocked(&mut voice, &b);
                let saved = serde_json::from_value(json!(voice.store())).unwrap();
                let mut restored = VoiceConsumer::from_store(3, saved).unwrap();
                for instance in [&mut voice, &mut restored] {
                    let cache = json!(instance.store().get(id(A)).unwrap());
                    assert_eq!(
                        instance.observe_records(id(A), [cache]),
                        Err(Error::Suspended)
                    );
                    read(instance, Refresh, Ok(vec![active_seven()])).unwrap();
                    assert_eq!(instance.store().voice(id(A)), Err(Error::Suspended));
                    // A fonte ainda pode estar na 7.
                    assert_eq!(
                        read(instance, Reconfirm, Ok(vec![active_seven()])),
                        Ok(vec![])
                    );
                    assert!(instance.store().voice(id(A)).is_ok());
                }
                assert_eq!(voice.try_start(&b), Ok(true));
            }
        }
    }
}

#[test]
fn connection_loss_or_a_wrong_image_cannot_resolve_a_contradiction() {
    for path in PATHS {
        let (mut voice, b) = prepared();
        assert!(read(&mut voice, Observe, Ok(vec![image(A, 7, false, 7)])).is_err());
        assert_eq!(
            read(&mut voice, path, Err(Error::Unavailable)),
            Err(Error::Unavailable)
        );
        blocked(&mut voice, &b);
        let mut partial = active_seven();
        for field in ["dashboard_changed_sections", "tts_last_disabled_revision"] {
            partial.as_object_mut().unwrap().remove(field);
        }
        for wrong in [
            vec![],
            vec![partial],
            vec![image(B, 7, true, 0)],
            vec![active_seven(), active_seven()],
            vec![json!({"guild_id":A,"type":"user","user_id":3,"dashboard_revision":99})],
        ] {
            assert!(read(&mut voice, Reconfirm, Ok(wrong)).is_err());
            blocked(&mut voice, &b);
        }
        assert_eq!(
            read(&mut voice, Observe, Ok(vec![active_seven()])),
            Err(Error::Suspended)
        );
        assert_eq!(
            read(&mut voice, Reconfirm, Ok(vec![active_seven()])),
            Ok(vec![])
        );
        assert_eq!(voice.try_start(&b), Ok(true));
        assert_eq!(voice.try_start(&b), Ok(false));
    }
}

#[test]
fn an_unrecoverable_conversion_error_requires_a_new_read() {
    for path in PATHS {
        for error in [
            Error::InvalidGuildId,
            Error::InvalidRevision,
            Error::InvalidDocument,
        ] {
            let (mut voice, b) = prepared();
            assert_eq!(read(&mut voice, path, Err(error)), Err(error));
            blocked(&mut voice, &b);
            assert_eq!(
                read(&mut voice, Observe, Ok(vec![active_seven()])),
                Err(Error::Suspended)
            );
            assert_eq!(
                read(&mut voice, Reconfirm, Ok(vec![active_seven()])),
                Ok(vec![])
            );
            assert_eq!(voice.try_start(&b), Ok(true));
        }
    }
}

#[test]
fn a_profile_from_another_guild_neither_suspends_nor_confirms() {
    for path in PATHS {
        let (mut voice, b) = prepared();
        let mut profile = image(B, 99, false, 99);
        profile["user_id"] = json!(3);
        assert_eq!(
            read(&mut voice, path, Ok(vec![profile.clone()])),
            Err(Error::NotGuild)
        );
        assert!(voice.store().voice(id(A)).is_ok());
        assert!(voice.store().voice(id(B)).is_ok());
        assert!(read(&mut voice, Observe, Ok(vec![image(A, 7, false, 7)])).is_err());
        assert_eq!(
            read(&mut voice, path, Ok(vec![profile])),
            Err(Error::NotGuild)
        );
        blocked(&mut voice, &b);
    }
}
