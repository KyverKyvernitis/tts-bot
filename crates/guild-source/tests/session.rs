//! #48. A sessão recebe comandos. Somente a fonte fornece os registros.
use guild_source::{BotSession, Source};
use osaka_store::{Error, GuildId};
use serde_json::{json, Value};
use std::{cell::Cell, rc::Rc};

const ID: u64 = 9_007_199_254_740_993;
const CUT: &str = "tts_last_disabled_revision";

fn image(revision: u64, enabled: bool, cut: u64) -> Value {
    json!({
        "guild_id":ID,"type":"guild","dashboard_revision":revision,
        "dashboard_section_revisions":{"tts":revision},"tts_enabled":enabled,
        "tts_last_disabled_revision":cut,"bot_prefix":"!","tts_voice_channel_id":422,
        "tts_voice_session_id":"47d103e5-9648-4ba5-b7ae-f902dfe26d41"
    })
}

type Batch = Result<Vec<Value>, Error>;

#[derive(Clone, Default)]
struct Fixture(Rc<Cell<Option<Batch>>>);

impl Source for Fixture {
    fn fetch(&mut self, id: GuildId) -> Batch {
        assert_eq!(id.to_bson_long().unwrap(), 9_007_199_254_740_993);
        self.0.take().expect("consulta indevida ou repetida")
    }
}

struct Lab {
    bot: BotSession<Fixture>,
    source: Fixture,
}

impl Lab {
    fn new() -> Self {
        let source = Fixture::default();
        Self {
            bot: BotSession::new(source.clone()),
            source,
        }
    }

    fn step(&mut self, mut event: Value) -> Value {
        if event.get("guild_id").is_none() {
            event["guild_id"] = json!(ID.to_string());
        }
        let reply = self.bot.step(event).unwrap();
        assert_eq!(reply["guild_id"], ID.to_string());
        assert_eq!(reply["ok"], reply.get("error").is_none());
        reply
    }

    fn read(&mut self, op: &str, rows: Batch) -> Value {
        self.source.0.set(Some(rows));
        let reply = self.step(json!({"op":op,"guild_id":ID}));
        assert!(
            self.source.0.take().is_none(),
            "fonte não consultada em {op}"
        );
        reply
    }

    fn prepare(&mut self) {
        assert_eq!(
            self.read("observe", Ok(vec![image(7, true, 0)]))["state"]["voice_ready"],
            true
        );
        for event in [
            json!({"op":"admit","entries":[{"token":2,"group":"B","signature":"B"}]}),
            json!({"op":"reserve"}),
            json!({"op":"prepared","token":2}),
        ] {
            assert_eq!(self.step(event)["ok"], true);
        }
    }
}

#[test]
fn refresh_needs_a_marker_before_fetch_and_requests_cannot_supply_records() {
    let mut lab = Lab::new();
    // Sem base não há marcador. A fonte falharia o teste se fosse chamada.
    assert_eq!(lab.step(json!({"op":"refresh"}))["error"], "unavailable");
    lab.prepare();
    for op in [
        json!("observe"),
        json!("refresh"),
        json!("reconfirm"),
        json!(0),
    ] {
        for event in [
            json!({"guild_id":ID,"op":op,"records":[image(8,false,8)]}),
            json!({"guild_id":ID,"op":op,"records":null}),
            json!({"guild_id":ID,"op":op,"trusted":true}),
        ] {
            assert!(lab.bot.step(event).is_err());
        }
    }
    let state = lab.step(json!({"op":"status"}));
    assert_eq!(state["state"]["revision"], 7);
    assert_eq!(state["state"]["reserved"], 2);
}

#[test]
fn missing_and_null_cuts_block_admission_until_an_explicit_zero() {
    let mut lab = Lab::new();
    let mut raw = image(7, true, 0);
    raw.as_object_mut().unwrap().remove(CUT).unwrap();
    let partial = lab.read("observe", Ok(vec![raw.clone()]));
    assert_eq!(partial["error"], "suspended");
    assert_eq!(partial["state"]["revision"], 7);
    let offer = json!({"op":"admit","entries":[{"token":2,"group":"B","signature":"B"}]});
    assert_eq!(lab.step(offer.clone())["error"], "suspended");
    raw[CUT] = Value::Null;
    assert_eq!(
        lab.read("reconfirm", Ok(vec![raw.clone()]))["error"],
        "invalid_document"
    );
    assert_eq!(
        lab.step(json!({"op":"status"}))["state"]["voice_ready"],
        false
    );
    raw[CUT] = json!(0);
    let full = lab.read("reconfirm", Ok(vec![raw]));
    assert_eq!(full["result"]["new_receipts"], 0);
    assert_eq!(full["state"]["voice_ready"], true);
    assert_eq!(lab.step(offer)["ok"], true);
}

#[test]
fn refresh_replaces_the_prefix_and_session_and_ignores_a_late_image() {
    let mut lab = Lab::new();
    lab.prepare();
    let mut fresh = image(7, true, 0);
    fresh["bot_prefix"] = json!("?");
    fresh["tts_voice_session_id"] = json!("3dd8813b-ef89-4fee-9537-c2338147742a");
    assert_eq!(lab.read("refresh", Ok(vec![fresh.clone()]))["ok"], true);
    assert_eq!(
        lab.read("refresh", Ok(vec![image(6, true, 0)]))["error"],
        "invalid_revision"
    );
    // A confirmação compara o documento inteiro, inclusive o UUID no mesmo canal.
    assert_eq!(lab.read("reconfirm", Ok(vec![fresh]))["ok"], true);
    let ping = json!({"op":"command","command":{
        "bot_id":10,"channel_id":11,"actor_id":12,"event_id":13,"utility":true,
        "now_ms":1,"deadline_ms":2,"input":{"kind":"message","content":"?ping"}
    }});
    assert_eq!(lab.step(ping.clone())["result"]["route"], "ping");
    assert_eq!(lab.step(ping)["error"], "duplicate");
}

#[test]
fn a_profile_cannot_hide_a_disable_in_either_order_or_confirm_it() {
    let profile = json!({"type":"user","user_id":99,"guild_id":ID,"dashboard_revision":90});
    for op in ["observe", "refresh", "reconfirm"] {
        for reverse in [false, true] {
            let mut lab = Lab::new();
            lab.prepare();
            let off = image(8, false, 8);
            let mut mixed = vec![profile.clone(), off.clone()];
            if reverse {
                mixed.reverse();
            }
            assert_eq!(lab.read(op, Ok(mixed))["error"], "not_guild");
            assert_eq!(
                lab.read("reconfirm", Ok(vec![profile.clone()]))["error"],
                "not_guild"
            );
            assert_eq!(
                lab.read("reconfirm", Ok(vec![image(7, true, 0)]))["ok"],
                false
            );
            assert_eq!(
                lab.step(json!({"op":"first_frame","token":2}))["error"],
                "suspended"
            );
            let result = lab.read("reconfirm", Ok(vec![off]));
            assert_eq!(result["result"]["new_receipts"], 1);
            assert_eq!(result["state"]["revision"], 8);
            assert_eq!(result["state"]["discarded"], json!([2]));
            assert_eq!(
                lab.step(json!({"op":"first_frame","token":2}))["error"],
                "stale_token"
            );
        }
    }
}

#[test]
fn only_a_fresh_confirmation_after_an_outage_releases_the_reservation_once() {
    let mut lab = Lab::new();
    lab.prepare();
    let original = image(7, true, 0);
    assert_eq!(
        lab.read("observe", Ok(vec![image(7, false, 7)]))["error"],
        "invalid_revision"
    );
    let failed = lab.read("reconfirm", Err(Error::Unavailable));
    assert_eq!(failed["error"], "unavailable");
    assert_eq!(failed["state"]["voice_ready"], false);
    assert_eq!(failed["state"]["reserved"], 2);
    assert_eq!(
        lab.read("observe", Ok(vec![original.clone()]))["error"],
        "suspended"
    );
    assert_eq!(
        lab.read("refresh", Ok(vec![original.clone()]))["state"]["voice_ready"],
        false
    );
    let start = json!({"op":"first_frame","token":2});
    assert_eq!(lab.step(start.clone())["error"], "suspended");
    assert_eq!(
        lab.read("reconfirm", Ok(vec![original]))["state"]["reserved"],
        2
    );
    assert_eq!(lab.step(start.clone())["state"]["playing"], 2);
    assert_eq!(lab.step(start)["ok"], false);
}
