//! Verificações nativas sobre os dados que lab/mongo.mjs prepara em loopback.
#![forbid(unsafe_code)]
use guild_source::{observe, reconfirm, refresh, MongoSource};
use osaka_store::{Error, GuildId};
use osaka_voice::{Reservation, VoiceConsumer};
use serde_json::json;
use tts_policy::pending::Entry;

fn prepare(voice: &mut VoiceConsumer, id: GuildId) -> Reservation {
    let entry = Entry {
        token: 2,
        group: "B".into(),
        signature: "B".into(),
    };
    assert!(voice.admit(id, vec![entry]).unwrap().accepted);
    let b = voice.reserve(id).unwrap();
    assert!(voice.prepared(&b));
    b
}

fn main() {
    let mut args = std::env::args().skip(1);
    let port = args.next().unwrap().parse().unwrap();
    let id = args.next().unwrap().parse().unwrap();
    let bad = args.next().unwrap().parse().unwrap();
    let mut mongo = MongoSource::loopback(port).unwrap();
    let mut voice = VoiceConsumer::new(3).unwrap();

    // A imagem simulada do cache antecede a troca de sessão no mesmo canal.
    observe(&mut voice, id, &mut mongo).unwrap();
    let current = voice.store().voice(id).unwrap();
    assert_eq!(current.dashboard_revision, 7);
    assert_eq!(current.extra["tts_defaults"]["voice"], "herdada");
    assert_eq!(current.extra["tts_voice_channel_id"], "9007199254740995");
    let mut old = current.clone();
    old.extra.insert("bot_prefix".into(), json!("?"));
    old.extra
        .insert("tts_voice_session_id".into(), json!("antiga"));
    let delayed = voice.read_bot(id, |_| Ok(old)).unwrap();
    refresh(&mut voice, id, &mut mongo).unwrap();
    assert_eq!(voice.finish_bot_read(delayed), Err(Error::Conflict));
    let current = voice.store().voice(id).unwrap();
    assert_eq!(current.bot_prefix(), "!");
    assert_eq!(current.extra["tts_voice_session_id"], "nova");

    // Uma leitura comum e uma de sessão não reconfirmam um cache contraditório.
    let mut conflict = json!(current);
    conflict["tts_enabled"] = json!(false);
    conflict["tts_last_disabled_revision"] = json!(7);
    let b = prepare(&mut voice, id);
    assert!(voice.observe_records(id, [conflict]).is_err());
    assert!(observe(&mut voice, id, &mut mongo).is_err());
    refresh(&mut voice, id, &mut mongo).unwrap();
    assert_eq!(voice.try_start(&b), Err(Error::Suspended));
    assert!(reconfirm(&mut voice, id, &mut mongo).unwrap().is_empty());
    assert_eq!(voice.try_start(&b), Ok(true));

    // Na outra guilda a fonte tem um desligamento com revisão ilegível.
    let cache = json!({"guild_id":bad, "type":"guild","dashboard_revision":7,
        "tts_enabled":true,"dashboard_section_revisions":{"tts":7},"tts_last_disabled_revision":0});
    voice.observe_records(bad, [cache.clone()]).unwrap();
    let other = prepare(&mut voice, bad);
    assert!(observe(&mut voice, bad, &mut mongo).is_err());
    assert!(refresh(&mut voice, bad, &mut mongo).is_err());
    assert!(reconfirm(&mut voice, bad, &mut mongo).is_err());
    assert_eq!(voice.observe_records(bad, [cache]), Err(Error::Suspended));
    assert_eq!(voice.try_start(&other), Err(Error::Suspended));
    assert_eq!(voice.queue(id).unwrap().current(), Some(2));
    println!("ok");
}
