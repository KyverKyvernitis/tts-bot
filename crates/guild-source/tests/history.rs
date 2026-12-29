//! #45. A fonte sintética e o motor de bot --replay recebem o mesmo histórico.
//! Reinício e consulta confiável são operações nativas, fora do protocolo JSON.
use bot::Replay;
use guild_source::{observe, reconfirm, refresh, replay_event, ReplayOp, Source};
use osaka_store::{Error, GuildId, ReceiptKey, Store};
use osaka_voice::{Reservation, VoiceConsumer};
use serde_json::{from_slice, json, to_vec, Value};
use std::collections::BTreeMap;
use tts_policy::pending::Entry;

const OLD: &str = "8f7fc2d9-d432-40bc-9876-06da62c63880";
const NEW: &str = "1c1252c1-03a4-4f68-8630-f78c6085613d";

fn guilds() -> [GuildId; 2] {
    // Os dois Long coincidem se tratados como ponto flutuante.
    ["9007199254740992", "9007199254740993"].map(|s| s.parse().unwrap())
}

fn tts(id: GuildId, revision: u64) -> Value {
    json!({
        "type":"guild", "guild_id":id.get(), "dashboard_revision":revision,
        "dashboard_section_revisions":{"tts":revision}, "dashboard_changed_sections":["tts"],
        "tts_enabled":revision != 8, "tts_last_disabled_revision":if revision == 7 {0} else {8},
        "bot_prefix":"!", "tts_voice_channel_id":422, "tts_voice_session_id":OLD
    })
}

#[derive(Default)]
struct Fixtures {
    rows: BTreeMap<u64, Vec<Value>>,
    calls: Vec<GuildId>,
}

impl Source for Fixtures {
    fn fetch(&mut self, id: GuildId) -> Result<Vec<Value>, Error> {
        self.calls.push(id);
        self.rows.get(&id.get()).cloned().ok_or(Error::Unavailable)
    }
}

struct History {
    source: Fixtures,
    voice: VoiceConsumer,
    replay: Replay,
}

impl History {
    fn new() -> Self {
        Self {
            source: Fixtures::default(),
            voice: VoiceConsumer::new(20).unwrap(),
            replay: Replay::default(),
        }
    }

    fn step(&mut self, id: GuildId, event: Value, ok: bool) -> Value {
        let input = from_slice(&to_vec(&event).unwrap()).unwrap();
        let reply = self.replay.step(input).unwrap();
        assert_eq!(reply["guild_id"], id.to_string());
        assert_eq!(reply["ok"], ok, "{event} => {reply}");
        let doc = self.voice.store().get(id).unwrap();
        let q = self.voice.queue(id);
        let ready = self.voice.store().voice(id).is_ok_and(|d| d.tts_enabled)
            && !q.is_some_and(|queue| queue.suspended());
        assert_eq!(
            reply["state"],
            json!({
                "revision":doc.dashboard_revision, "tts_revision":doc.tts_revision(),
                "tts_enabled":doc.tts_enabled, "voice_ready":ready,
                "generation":q.map(|q| q.generation()), "playing":q.and_then(|q| q.current()),
                "reserved":q.and_then(|q| q.reserved()), "next":q.and_then(|q| q.next()),
                "discarded":q.map(|q| q.discarded()).unwrap_or_default()
            }),
            "{event}"
        );
        reply
    }

    fn read(&mut self, id: GuildId, op: ReplayOp, rows: Vec<Value>) -> Vec<ReceiptKey> {
        self.source.rows.insert(id.get(), rows.clone());
        let before = self.source.calls.len();
        let keys = match op {
            ReplayOp::Observe => observe(&mut self.voice, id, &mut self.source).unwrap(),
            ReplayOp::Refresh => {
                refresh(&mut self.voice, id, &mut self.source).unwrap();
                vec![]
            }
        };
        assert_eq!(self.source.calls[before..], [id]);
        let reply = self.step(id, replay_event(id, op, rows), true);
        if op == ReplayOp::Observe {
            assert_eq!(reply["result"]["new_receipts"], keys.len());
        }
        keys
    }

    fn prepare(&mut self, id: GuildId) -> Reservation {
        assert!(self
            .read(id, ReplayOp::Observe, vec![tts(id, 7)])
            .is_empty());
        let entries = [2, 3].map(|token| Entry {
            token,
            group: token.to_string(),
            signature: token.to_string(),
        });
        assert!(self.voice.admit(id, entries.to_vec()).unwrap().accepted);
        self.step(
            id,
            json!({"guild_id":id,"op":"admit","entries":entries}),
            true,
        );
        let b = self.voice.reserve(id).unwrap();
        assert_eq!(b.token(), 2);
        self.step(id, json!({"guild_id":id,"op":"reserve"}), true);
        assert!(self.voice.prepared(&b));
        self.step(id, json!({"guild_id":id,"op":"prepared","token":2}), true);
        assert_eq!(self.voice.queue(id).unwrap().pending(), [3]);
        b
    }

    fn first_frame(&mut self, id: GuildId, b: &Reservation, plays: bool) {
        assert_eq!(self.voice.try_start(b), Ok(plays));
        self.step(
            id,
            json!({"guild_id":id,"op":"first_frame","token":b.token()}),
            plays,
        );
    }
}

#[test]
fn sequential_and_skipped_disable_cut_only_the_target_guild_once() {
    let [id, other] = guilds();
    for skip in [false, true] {
        let mut h = History::new();
        let b = h.prepare(id);
        let control = h.prepare(other);
        let mut cut = None;
        if !skip {
            let keys = h.read(id, ReplayOp::Observe, vec![tts(id, 8)]);
            assert_eq!(keys.len(), 1);
            cut = Some(keys[0].clone());
            assert!(!h.voice.store().voice(id).unwrap().tts_enabled);
            assert_eq!(h.voice.queue(id).unwrap().discarded(), [2, 3]);
        }
        let keys = h.read(id, ReplayOp::Observe, vec![tts(id, 9)]);
        assert_eq!(keys.len(), 1);
        let key = cut.as_ref().unwrap_or(&keys[0]);
        assert_eq!(key.revision, if skip { 9 } else { 8 });
        assert_eq!(
            h.voice
                .store()
                .voice(id)
                .unwrap()
                .tts_last_disabled_revision,
            8
        );
        for revision in [9, 7] {
            assert!(h
                .read(id, ReplayOp::Observe, vec![tts(id, revision)])
                .is_empty());
            assert_eq!(h.voice.deliver(key), Ok(2));
            let reply = h.step(
                id,
                json!({"guild_id":id,"op":"deliver","revision":key.revision}),
                true,
            );
            assert_eq!(reply["result"]["discarded_count"], 2);
            assert_eq!(h.voice.store().get(id).unwrap().dashboard_revision, 9);
            assert_eq!(h.voice.queue(id).unwrap().discarded(), [2, 3]);
        }
        h.first_frame(id, &b, false);
        assert_eq!(h.voice.store().voice(other).unwrap().dashboard_revision, 7);
        assert!(h.voice.queue(other).unwrap().discarded().is_empty());
        h.first_frame(other, &control, true);
    }
}

#[test]
fn birthday_only_advances_the_calendar_and_keeps_the_prepared_frame() {
    let id = guilds()[1];
    let mut h = History::new();
    let b = h.prepare(id);
    let mut eight = tts(id, 7);
    eight["dashboard_revision"] = json!(8);
    eight["dashboard_section_revisions"]["birthday"] = json!(8);
    eight["dashboard_changed_sections"] = json!(["birthday"]);
    let keys = h.read(id, ReplayOp::Observe, vec![eight]);
    assert_eq!(
        keys,
        [ReceiptKey {
            guild_id: id,
            section: "birthday".into(),
            revision: 8
        }]
    );
    assert_eq!(h.voice.store().pending(id), keys);
    assert_eq!(h.voice.store().voice(id).unwrap().tts_revision(), 7);
    assert!(h.voice.queue(id).unwrap().discarded().is_empty());
    h.first_frame(id, &b, true);
}

fn ping(id: GuildId, event: u64, content: &str) -> Value {
    json!({"guild_id":id, "op":"command","command":{
        "bot_id":10, "channel_id":11,"actor_id":12,"event_id":event,
        "utility":true, "now_ms":1,"deadline_ms":5,"input":{"kind":"message","content":content}
    }})
}

#[test]
fn lost_write_reply_refreshes_prefix_and_same_channel_session_before_a_delayed_reply() {
    let [other, id] = guilds();
    let mut h = History::new();
    let mut typed = tts(id, 7);
    typed.as_object_mut().unwrap().remove("bot_prefix");
    let legacy = json!({"guild_id":id.get(),"type":null,"bot_prefix":"!","tts_prefix":"~"});
    h.read(id, ReplayOp::Observe, vec![legacy.clone(), typed.clone()]);
    h.read(other, ReplayOp::Observe, vec![tts(other, 7)]);
    assert_eq!(
        h.step(id, ping(id, 1, "!ping"), true)["result"]["route"],
        "ping"
    );
    let delayed = h.voice.read_bot_records(id, |g| h.source.fetch(g)).unwrap();
    let independent = h
        .voice
        .read_bot_records(other, |g| h.source.fetch(g))
        .unwrap();

    // A escrita já chegou à fonte. O cache nunca recebeu sua resposta.
    typed["bot_prefix"] = json!("?");
    typed["tts_voice_session_id"] = json!(NEW);
    h.read(id, ReplayOp::Refresh, vec![typed, legacy]);
    assert_eq!(h.voice.finish_bot_read(delayed), Err(Error::Conflict));
    h.voice.finish_bot_read(independent).unwrap();
    let doc = h.voice.store().voice(id).unwrap();
    assert_eq!(doc.dashboard_revision, 7);
    assert_eq!(doc.bot_prefix(), "?");
    assert_eq!(doc.extra["tts_voice_channel_id"], 422);
    assert_eq!(doc.extra["tts_voice_session_id"], NEW);
    assert_eq!(doc.extra["tts_prefix"], "~");
    assert!(h.voice.store().pending(id).is_empty());
    assert_eq!(
        h.voice.store().get(other).unwrap().extra["tts_voice_session_id"],
        OLD
    );
    assert_eq!(
        h.step(id, ping(id, 2, "!ping"), false)["error"],
        "unsupported"
    );
    assert_eq!(
        h.step(id, ping(id, 3, "?ping"), true)["result"]["route"],
        "ping"
    );
    assert_eq!(
        h.step(other, ping(other, 2, "!ping"), true)["result"]["route"],
        "ping"
    );
}

#[test]
fn the_request_precedes_even_a_fetch_that_fails() {
    let id = guilds()[0];
    let mut h = History::new();
    assert_eq!(
        refresh(&mut h.voice, id, &mut h.source),
        Err(Error::Unavailable)
    );
    assert!(h.source.calls.is_empty());
    h.read(id, ReplayOp::Observe, vec![tts(id, 7)]);
    let late = h.voice.read_bot_records(id, |g| h.source.fetch(g)).unwrap();
    h.source.rows.remove(&id.get());
    assert_eq!(
        refresh(&mut h.voice, id, &mut h.source),
        Err(Error::Unavailable)
    );
    assert_eq!(h.source.calls, [id, id, id]);
    assert_eq!(h.voice.finish_bot_read(late), Err(Error::Conflict));
}

#[test]
fn restart_preserves_the_lost_receipt_without_reviving_the_old_reservation() {
    let id = guilds()[1];
    let mut h = History::new();
    let old = h.prepare(id);
    let keys = h.read(id, ReplayOp::Observe, vec![tts(id, 9)]);
    assert_eq!(keys.len(), 1);
    let key = &keys[0];
    let saved = to_vec(h.voice.store()).unwrap();
    for store in [
        from_slice(&saved).unwrap(),
        Store::from_rewritten_snapshot(&saved).unwrap(),
    ] {
        let mut restored = VoiceConsumer::from_store(20, store).unwrap();
        assert!(restored.queue(id).is_none());
        assert_eq!(restored.store().pending(id), keys);
        let before = h.source.calls.len();
        assert!(reconfirm(&mut restored, id, &mut h.source)
            .unwrap()
            .is_empty());
        assert_eq!(h.source.calls[before..], [id]);
        let entry = Entry {
            token: 2,
            group: "nova".into(),
            signature: "nova".into(),
        };
        assert!(restored.admit(id, vec![entry]).unwrap().accepted);
        let current = restored.reserve(id).unwrap();
        assert!(restored.prepared(&current));
        assert_eq!(restored.deliver(key), Ok(2));
        restored.confirm(key).unwrap();
        assert_eq!(restored.deliver(key), Ok(2));
        assert!(restored.store().pending(id).is_empty());
        assert_eq!(restored.try_start(&old), Ok(false));
        assert_eq!(restored.try_start(&current), Ok(true));
        assert!(restored.queue(id).unwrap().discarded().is_empty());
    }
}
