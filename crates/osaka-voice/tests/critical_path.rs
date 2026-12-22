//! #31. Uma edição de aniversário mantém vigente a revisão anterior de TTS.
//! As duas guildas usam os mesmos tokens e filas independentes.
use osaka_store::{Error, GuildDocument, GuildId, ReceiptKey, Store};
use osaka_voice::{Reservation, VoiceConsumer};
use serde_json::{from_value, json, Value};
use tts_policy::pending::Entry;

const B: u64 = 2;
const C: u64 = 3;
const D: u64 = 4;
const X: &str = "47d103e5-9648-4ba5-b7ae-f902dfe26d41";
const Y: &str = "3dd8813b-ef89-4fee-9537-c2338147742a";

fn guilds(reverse: bool) -> [GuildId; 2] {
    let mut pair = ["912345678901234567", "912345678901234568"].map(|s| s.parse().unwrap());
    if reverse {
        pair.reverse();
    }
    pair
}

fn twelve(id: GuildId) -> Value {
    json!({
        "type":"guild","guild_id":id,"dashboard_revision":12,
        "dashboard_changed_sections":["tts"],"dashboard_section_revisions":{"tts":12},
        "tts_enabled":true,"tts_last_disabled_revision":9,
        "bot_prefix":"_","tts_voice_channel_id":"123456789012345678",
        "tts_voice_session_id":X,"unrelated":{"owner":id}
    })
}

fn doc(value: &Value) -> GuildDocument {
    from_value(value.clone()).unwrap()
}

fn revision(mut value: Value, section: &str, revision: u64) -> Value {
    value["dashboard_revision"] = json!(revision);
    value["dashboard_changed_sections"] = json!([section]);
    value["dashboard_section_revisions"][section] = json!(revision);
    value
}

fn off(value: Value, cut: u64) -> Value {
    let mut next = revision(value, "tts", cut);
    next["tts_enabled"] = json!(false);
    next["tts_last_disabled_revision"] = json!(cut);
    next
}

fn on(value: Value, current: u64) -> Value {
    let mut next = revision(value, "tts", current);
    next["tts_enabled"] = json!(true);
    next
}

fn key(id: GuildId, section: &str, revision: u64) -> ReceiptKey {
    ReceiptKey {
        guild_id: id,
        section: section.to_owned(),
        revision,
    }
}

#[derive(Debug, Clone, Copy)]
enum Edit {
    Prefix,
    Session,
    Both,
}

impl Edit {
    fn apply(self, mut value: Value) -> Value {
        if matches!(self, Self::Prefix | Self::Both) {
            value["bot_prefix"] = json!("!");
        }
        if matches!(self, Self::Session | Self::Both) {
            value["tts_voice_session_id"] = json!(Y);
        }
        value
    }
}

#[derive(Debug, Clone, Copy)]
enum Answer {
    Keep,
    Disable,
    SkipDisable,
}

#[derive(Debug, Clone, Copy)]
enum Conflict {
    Opposite,
    LaterCut,
}

impl Conflict {
    fn wire(self, id: GuildId) -> Value {
        // A 12 atrasada também traz um canal e um prefixo diferentes.
        let mut value = twelve(id);
        value["bot_prefix"] = json!("?");
        value["tts_voice_channel_id"] = json!("123456789012345679");
        match self {
            Self::Opposite => off(value, 12),
            Self::LaterCut => {
                value["tts_last_disabled_revision"] = json!(11);
                value
            }
        }
    }
}

fn entry(token: u64) -> Entry {
    Entry {
        token,
        group: token.to_string(),
        signature: if token == D { B } else { token }.to_string(),
    }
}

fn prepare(api: &mut VoiceConsumer, g: GuildId) -> Reservation {
    assert!(api.observe_records(g, [twelve(g)]).unwrap().is_empty());
    assert!(api.admit(g, vec![entry(B), entry(C)]).unwrap().accepted);
    let ready = api.reserve(g).unwrap();
    assert_eq!(ready.token(), B);
    assert!(api.prepared(&ready));
    assert_eq!(api.queue(g).unwrap().pending(), [C]);
    ready
}

fn edit_bot(api: &mut VoiceConsumer, g: GuildId, value: &Value) -> Result<(), Error> {
    let reply = api.read_bot(g, |id| {
        assert_eq!(id, g);
        Ok(doc(value))
    })?;
    api.finish_bot_read(reply)
}

fn held(api: &mut VoiceConsumer, g: GuildId, b: &Reservation, accepted: &Value) {
    assert_eq!(api.store().voice(g), Err(Error::Suspended));
    assert_eq!(api.store().get(g), Some(&doc(accepted)));
    assert_eq!(api.try_start(b), Err(Error::Suspended));
    assert_eq!(api.admit(g, vec![entry(D)]), Err(Error::Suspended));
    let q = api.queue(g).unwrap();
    assert!(q.suspended());
    assert_eq!(q.current(), None);
    assert_eq!(q.reserved(), Some(B));
    assert_eq!(q.pending(), [C]);
    assert!(q.discarded().is_empty());
}

fn play_once(api: &mut VoiceConsumer, g: GuildId, b: &Reservation) {
    assert_eq!(api.try_start(b), Ok(true));
    assert_eq!(api.try_start(b), Ok(false));
    assert!(api.finish(b));
    assert!(!api.finish(b));
    let q = api.queue(g).unwrap();
    assert!(q.discarded().is_empty());
    assert_eq!(q.pending(), [C]);
    assert_eq!(api.reserve(g).unwrap().token(), C);
}

fn store_restart(api: &VoiceConsumer) -> VoiceConsumer {
    let bytes = serde_json::to_vec(api.store()).unwrap();
    let restored: Store = serde_json::from_slice(&bytes).unwrap();
    VoiceConsumer::from_store(3, restored).unwrap()
}

fn cut_and_resume(api: &mut VoiceConsumer, g: GuildId, b: &Reservation, current: &Value) {
    let accepted = doc(current);
    let revision = accepted.tts_revision();
    let tts = key(g, "tts", revision);
    let before = api.store().pending(g);
    assert!(before.contains(&tts));
    assert_eq!(api.store().voice(g), Ok(&accepted));
    assert_eq!(
        api.queue(g).unwrap().receipt(revision).unwrap().discarded,
        [B, C]
    );
    assert_eq!(api.queue(g).unwrap().discarded(), [B, C]);
    assert_eq!(api.try_start(b), Ok(false));

    // A resposta se perdeu após o efeito. Uma nova instância recupera
    // a contagem gravada antes de qualquer repetição do evento.
    let mut restored = store_restart(api);
    assert!(restored.queue(g).is_none());
    assert_eq!(restored.store().pending(g), before);
    assert_eq!(restored.deliver(&tts), Ok(2));
    assert_eq!(restored.deliver(&tts), Ok(2));
    restored.confirm(&tts).unwrap();
    assert!(!restored.store().pending(g).contains(&tts));
    assert_eq!(restored.deliver(&tts), Ok(2));

    // Na instância cuja fila continua viva, não repetir o descarte.
    assert_eq!(api.observe_records(g, [current.clone()]), Ok(vec![]));
    assert_eq!(api.reconfirm_voice(g, |_| Ok(accepted.clone())), Ok(vec![]));
    assert_eq!(api.deliver(&tts), Ok(2));
    if !accepted.tts_enabled {
        assert!(!api.admit(g, vec![entry(D)]).unwrap().accepted);
        let enabled = on(current.clone(), revision + 1);
        let next = key(g, "tts", revision + 1);
        assert_eq!(api.observe_records(g, [enabled]), Ok(vec![next.clone()]));
        assert_eq!(api.deliver(&next), Ok(0));
        api.confirm(&next).unwrap();
    }
    assert!(api.admit(g, vec![entry(D)]).unwrap().accepted);
    let d = api.reserve(g).unwrap();
    assert_eq!(d.token(), D);
    assert!(api.prepared(&d));
    // Reentregar o recibo antigo com a fila novamente ocupada.
    assert_eq!(api.deliver(&tts), Ok(2));
    api.confirm(&tts).unwrap();
    assert_eq!(api.deliver(&tts), Ok(2));
    assert_eq!(api.queue(g).unwrap().discarded(), [B, C]);
    assert_eq!(api.try_start(b), Ok(false));
    assert_eq!(api.try_start(&d), Ok(true));
    assert_eq!(api.queue(g).unwrap().current(), Some(D));
    assert!(!api.finish(b));
    assert!(api.finish(&d));
}

#[derive(Clone, Copy, Debug)]
enum Via {
    Records,
    Bot,
    Source,
}

fn calendar_case(reverse: bool, edit: Edit, conflict: Conflict, via: Via, answer: Answer) {
    let [g, h] = guilds(reverse);
    let mut api = VoiceConsumer::new(3).unwrap();
    let b = prepare(&mut api, g);
    let control = prepare(&mut api, h);
    let local = edit.apply(twelve(g));
    edit_bot(&mut api, g, &local).unwrap();
    assert_eq!(api.store().voice(g), Ok(&doc(&local)));
    assert!(api.store().pending(g).is_empty());
    let calendar = revision(local.clone(), "birthday", 13);
    let birthday = key(g, "birthday", 13);
    assert_eq!(
        api.observe_records(g, [calendar.clone()]),
        Ok(vec![birthday.clone()])
    );
    assert_eq!(api.store().voice(g), Ok(&doc(&calendar)));
    assert_eq!(api.queue(g).unwrap().snapshot().unwrap().revision, 13);

    // Revisão TTS superada e marca anterior deixam a reserva legítima intacta.
    let old = off(twelve(g), 11);
    let mut lower = twelve(g);
    lower["tts_last_disabled_revision"] = json!(8);
    for stale in [old, lower] {
        assert_eq!(api.observe_records(g, [stale]), Ok(vec![]));
        assert_eq!(api.store().voice(g), Ok(&doc(&calendar)));
        assert!(!api.queue(g).unwrap().suspended());
    }

    let late = conflict.wire(g);
    match via {
        Via::Records => assert_eq!(api.observe_records(g, [late]), Err(Error::InvalidRevision)),
        Via::Bot => assert_eq!(edit_bot(&mut api, g, &late), Err(Error::InvalidRevision)),
        Via::Source => assert_eq!(
            api.reconfirm_voice(g, |_| Ok(doc(&late))),
            Err(Error::InvalidRevision)
        ),
    }
    held(&mut api, g, &b, &calendar);
    assert_eq!(
        api.observe_records(g, [calendar.clone()]),
        Err(Error::Suspended)
    );
    assert_eq!(
        api.reconfirm_voice(g, |_| Ok(doc(&local))),
        Err(Error::InvalidRevision)
    );
    assert_eq!(api.store().pending(g), std::slice::from_ref(&birthday));
    held(&mut api, g, &b, &calendar);

    // Os tokens de h são iguais aos de g. O bloqueio é local.
    assert_eq!(api.store().voice(h), Ok(&doc(&twelve(h))));
    assert!(api.store().pending(h).is_empty());
    play_once(&mut api, h, &control);
    held(&mut api, g, &b, &calendar);

    let current = match answer {
        Answer::Keep => calendar.clone(),
        Answer::Disable => off(calendar.clone(), 14),
        Answer::SkipDisable => on(off(calendar.clone(), 14), 15),
    };
    let result = api
        .reconfirm_voice(g, |id| {
            assert_eq!(id, g);
            Ok(doc(&current))
        })
        .unwrap();
    match answer {
        Answer::Keep => {
            assert!(result.is_empty());
            assert_eq!(api.store().voice(g), Ok(&doc(&calendar)));
            play_once(&mut api, g, &b);
        }
        _ => {
            assert_eq!(result, [key(g, "tts", doc(&current).tts_revision())]);
            cut_and_resume(&mut api, g, &b, &current);
        }
    }
    assert_eq!(api.deliver(&birthday), Err(Error::InvalidUpdate));
    assert_eq!(api.confirm(&birthday), Err(Error::InvalidUpdate));
    assert_eq!(api.store().pending(g), [birthday]);
    assert_eq!(api.store().voice(h), Ok(&doc(&twelve(h))));
    assert_eq!(api.queue(h).unwrap().reserved(), Some(C));
    assert!(api.queue(h).unwrap().discarded().is_empty());
}

#[test]
fn birthday_keeps_the_current_tts_evidence_in_each_guild() {
    for reverse in [false, true] {
        for edit in [Edit::Prefix, Edit::Session, Edit::Both] {
            for conflict in [Conflict::Opposite, Conflict::LaterCut] {
                for via in [Via::Records, Via::Bot, Via::Source] {
                    for answer in [Answer::Keep, Answer::Disable, Answer::SkipDisable] {
                        calendar_case(reverse, edit, conflict, via, answer);
                    }
                }
            }
        }
    }
}

#[test]
fn incomplete_thirteen_requires_repair_without_losing_a_prepared_item() {
    for reverse in [false, true] {
        for field in ["birthday", "tts_enabled", "tts_last_disabled_revision"] {
            for by_source in [false, true] {
                let [g, h] = guilds(reverse);
                let mut api = VoiceConsumer::new(3).unwrap();
                let b = prepare(&mut api, g);
                let control = prepare(&mut api, h);
                let base = Edit::Both.apply(twelve(g));
                edit_bot(&mut api, g, &base).unwrap();
                let full = revision(base.clone(), "birthday", 13);
                let mut partial = full.clone();
                if field == "birthday" {
                    partial["dashboard_section_revisions"]
                        .as_object_mut()
                        .unwrap()
                        .remove(field);
                } else {
                    partial.as_object_mut().unwrap().remove(field);
                }
                assert_eq!(
                    api.observe_records(g, [partial]),
                    Err(Error::InvalidRevision),
                    "{field}"
                );
                held(&mut api, g, &b, &base);
                assert!(api.store().pending(g).is_empty());
                assert_eq!(edit_bot(&mut api, g, &twelve(g)), Err(Error::Conflict));
                held(&mut api, g, &b, &base);
                let keys = if by_source {
                    api.reconfirm_voice(g, |_| Ok(doc(&full)))
                } else {
                    api.observe_records(g, [full.clone()])
                };
                assert_eq!(keys, Ok(vec![key(g, "birthday", 13)]));
                assert_eq!(api.store().voice(g), Ok(&doc(&full)));
                play_once(&mut api, g, &b);
                play_once(&mut api, h, &control);
            }
        }
    }
}
#[test]
fn raw_12_after_13_keeps_only_the_current_stamp() {
    let mut counts = [0usize; 4];
    for reverse in [false, true] {
        for shape in 0..8 {
            for cut in [false, true] {
                let [g, h] = guilds(reverse);
                let mut api = VoiceConsumer::new(3).unwrap();
                let b = prepare(&mut api, g);
                let other = prepare(&mut api, h);
                let local = Edit::Both.apply(twelve(g));
                let reply = api
                    .read_bot_records(g, |seen| {
                        assert_eq!(seen, g);
                        Ok(vec![local.clone()])
                    })
                    .unwrap();
                api.finish_bot_read(reply).unwrap();
                let calendar = revision(local.clone(), "birthday", 13);
                let badge = key(g, "birthday", 13);
                assert_eq!(
                    api.observe_records(g, [calendar.clone()]),
                    Ok(vec![badge.clone()])
                );
                let mut raw = Conflict::Opposite.wire(g);
                match shape {
                    0 => {}
                    1 => raw = Conflict::LaterCut.wire(g),
                    2 => raw["tts_enabled"] = Value::Null,
                    3 => raw["tts_last_disabled_revision"] = Value::Null,
                    4 => {
                        raw["dashboard_section_revisions"]["birthday"] = json!("old");
                    }
                    5 => {
                        raw = off(twelve(g), 11);
                        raw["tts_enabled"] = Value::Null;
                    }
                    6 => {
                        raw = twelve(g);
                        raw["tts_last_disabled_revision"] = json!(8);
                    }
                    _ => raw["dashboard_section_revisions"]["tts"] = Value::Null,
                }
                let result = api
                    .read_bot_records(g, |_| Ok(vec![raw]))
                    .and_then(|answer| api.finish_bot_read(answer));
                assert!(result.is_err());
                assert_eq!(api.store().get(g), Some(&doc(&calendar)));
                assert_eq!(api.store().pending(g), std::slice::from_ref(&badge));
                play_once(&mut api, h, &other);
                if shape >= 5 {
                    assert_eq!(api.store().voice(g), Ok(&doc(&calendar)));
                    play_once(&mut api, g, &b);
                    counts[0] += 1;
                    continue;
                }
                held(&mut api, g, &b, &calendar);
                assert!(api.observe_records(g, [calendar.clone()]).is_err());
                assert!(api.reconfirm_voice(g, |_| Ok(doc(&local))).is_err());
                let mut restart = store_restart(&api);
                assert_eq!(restart.store().voice(g), Err(Error::Suspended));
                assert_eq!(restart.admit(g, vec![entry(D)]), Err(Error::Suspended));
                held(&mut api, g, &b, &calendar);
                counts[1] += 1;
                if cut {
                    let current = off(calendar, 14);
                    assert_eq!(
                        api.reconfirm_voice(g, |_| Ok(doc(&current))),
                        Ok(vec![key(g, "tts", 14)])
                    );
                    cut_and_resume(&mut api, g, &b, &current);
                    counts[2] += 1;
                } else {
                    assert_eq!(api.reconfirm_voice(g, |_| Ok(doc(&calendar))), Ok(vec![]));
                    play_once(&mut api, g, &b);
                    counts[3] += 1;
                }
                assert_eq!(api.store().pending(g), [badge]);
            }
        }
    }
    println!("raw controls, blocked, cut, keep = {counts:?}");
    assert_eq!(counts, [12, 20, 10, 10]);
}

#[test]
fn raw_request_issued_before_calendar_cannot_replace_a_newer_observation() {
    for reverse in [false, true] {
        let [g, h] = guilds(reverse);
        let mut api = VoiceConsumer::new(3).unwrap();
        let b = prepare(&mut api, g);
        let other = prepare(&mut api, h);
        let late = api
            .read_bot_records(g, |_| Ok(vec![Edit::Both.apply(twelve(g))]))
            .unwrap();
        let current = revision(twelve(g), "birthday", 13);
        assert_eq!(
            api.observe_records(g, [current.clone()]),
            Ok(vec![key(g, "birthday", 13)])
        );
        assert_eq!(api.finish_bot_read(late), Err(Error::Conflict));
        assert_eq!(api.store().voice(g), Ok(&doc(&current)));
        play_once(&mut api, g, &b);
        play_once(&mut api, h, &other);
    }
}
