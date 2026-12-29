//! Reconfirmação de voz e leitura da sessão no processo integrado de laboratório.
#![forbid(unsafe_code)]
use bot::Replay;
use guild_source::{replay_event, MongoSource, ReplayOp, Source};
use osaka_store::{Error, GuildId};
use serde_json::json;

fn main() {
    let mut args = std::env::args().skip(1);
    let port = args.next().unwrap().parse().unwrap();
    let id: GuildId = args.next().unwrap().parse().unwrap();
    let bad: GuildId = args.next().unwrap().parse().unwrap();
    let mut source = MongoSource::loopback(port).unwrap();
    let mut lab = Replay::default();
    let initial = replay_event(id, ReplayOp::Observe, source.fetch(id).unwrap());
    for event in [
        initial.clone(),
        json!({"op":"admit","guild_id":id,"entries":[{"token":2,"group":"B","signature":"B"}]}),
        json!({"op":"reserve","guild_id":id}),
        json!({"op":"prepared","guild_id":id,"token":2}),
    ] {
        assert_eq!(lab.step(event).unwrap()["ok"], true);
    }
    let mut conflict = initial.clone();
    let rows = conflict["records"].as_array_mut().unwrap();
    let row = rows.iter_mut().find(|r| r["type"] == "guild").unwrap();
    row["tts_enabled"] = json!(false);
    row["tts_last_disabled_revision"] = json!(7);
    assert_eq!(lab.step(conflict).unwrap()["ok"], false);
    assert_eq!(lab.step(initial).unwrap()["ok"], false);
    let start = json!({"op":"first_frame","guild_id":id,"token":2});
    lab.refresh_from(id, |key| source.fetch(key)).unwrap();
    assert_eq!(lab.step(start.clone()).unwrap()["ok"], false);
    assert_eq!(
        lab.reconfirm_from(id, |_| Err(Error::Unavailable)),
        Err(Error::Unavailable)
    );
    assert_eq!(lab.step(start.clone()).unwrap()["ok"], false);
    assert!(lab
        .reconfirm_from(id, |key| source.fetch(key))
        .unwrap()
        .is_empty());
    assert_eq!(lab.step(start.clone()).unwrap()["ok"], true);
    assert_eq!(lab.step(start).unwrap()["ok"], false);
    assert!(lab.reconfirm_from(bad, |key| source.fetch(key)).is_err());
    let status = lab.step(json!({"op":"status","guild_id":bad})).unwrap();
    assert_eq!(status["state"]["voice_ready"], false);
    println!("ok");
}
