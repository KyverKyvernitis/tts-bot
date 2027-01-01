//! #56. Tentativas de trocar a identidade, reutilizar um evento ou confirmar
//! um cartão depois da revogação, sem transporte externo nem banco.
use guild_source::{
    gateway::{Dispatch, DispatchKind},
    hybrid::{Access, Hybrid, MAX_LINE},
    pool::GuildPool,
    Source,
};
use osaka_store::{Error, GuildId};
use serde_json::{json, Value};
use std::{
    sync::{
        atomic::{AtomicU64, Ordering::SeqCst},
        Arc,
    },
    time::{Duration, Instant},
};

struct Fixture;

impl Source for Fixture {
    fn fetch(&mut self, id: GuildId) -> Result<Vec<Value>, Error> {
        assert_eq!(id.get(), 1);
        Ok(vec![json!({
            "guild_id":"1", "type":"guild", "bot_prefix":"ΟΣ", "dashboard_revision":7,
            "dashboard_section_revisions":{"tts":7}, "tts_enabled":true, "tts_last_disabled_revision":0
        })])
    }
}

fn access() -> Access {
    serde_json::from_value(json!({
        "actor_id":"12", "channel_id":"11", "guild_id":"1", "until_ms":2000,
        "antibot":false, "author_bot":false, "update_channel":false,
        "utility":true, "manage_threads":true, "card":{"message_id":"50","protocol":"42"}
    }))
    .unwrap()
}

fn receiver(clock: impl Fn() -> u64 + Send + Sync + 'static) -> Hybrid<Fixture> {
    let pool = GuildPool::new(1, 8, 2, |_| Fixture).unwrap();
    let mut h = Hybrid::new(pool, "10".parse().unwrap(), clock);
    h.cache(access()).unwrap();
    h
}

fn message(event: u64) -> Dispatch {
    Dispatch {
        kind: DispatchKind::MessageCreate,
        seq: 2,
        data: json!({"id":event.to_string(), "guild_id":"1", "channel_id":"11",
            "author":{"id":"12"}, "content":"\u{1e}ΟΣping"}),
    }
}

fn click(event: u64) -> Dispatch {
    Dispatch {
        kind: DispatchKind::InteractionCreate,
        seq: 3,
        data: json!({"id":event.to_string(), "guild_id":"1", "channel_id":"11",
            "member":{"user":{"id":"12"}}, "application_id":"10", "type":3,
            "message":{"id":"50","guild_id":"1","channel_id":"11","author":{"id":"10"}},
            "data":{"component_type":2,"custom_id":"feedback:resolve:42"}}),
    }
}

fn approval(event: u64) -> Value {
    json!({"v":1,"event_id":event.to_string(),"status":"ok","action":"resolve_confirmation",
           "ephemeral":true,"protocol":"42"})
}

fn line(value: Value) -> Vec<u8> {
    format!("{value}\n").into_bytes()
}

fn ready(h: &Hybrid<Fixture>) {
    // O instante real serve apenas de limite de segurança do teste.
    let limit = Instant::now() + Duration::from_secs(5);
    while h.metrics().outstanding != 0 {
        assert!(Instant::now() < limit);
        std::thread::yield_now();
    }
}

fn only(h: &mut Hybrid<Fixture>) -> Value {
    ready(h);
    let reply = h.poll().unwrap();
    assert_eq!(h.poll(), None);
    reply
}

fn request(h: &mut Hybrid<Fixture>, event: u64) {
    h.submit(click(event), 1500).unwrap();
    assert_eq!(only(h)["request"]["event_id"], event.to_string());
}

// Mesmo uma recusa esgota a chamada. Outra resposta não pode substituí-la.
fn refused(h: &mut Hybrid<Fixture>, event: u64, bytes: &[u8], reason: &str) {
    let key = event.to_string().parse().unwrap();
    assert_eq!(h.finish_feedback(key, bytes), Err(reason));
    assert_eq!(
        h.finish_feedback(key, &line(approval(event))),
        Err("not_pending")
    );
    assert_eq!(h.poll(), None);
}

#[test]
fn mismatched_members_cards_or_apps_never_reach_a_worker() {
    let mut h = receiver(|| 0);
    for (i, (path, value, reason)) in [
        ("/channel_id", json!("13"), "unknown_member"),
        ("/guild_id", json!("2"), "unknown_member"),
        ("/member/user/id", json!("13"), "unknown_member"),
        ("/member/user/id", json!(12), "invalid_id"),
        ("/member/user/id", json!("012"), "invalid_id"),
        ("/application_id", json!("13"), "wrong_application"),
        ("/message/id", json!("51"), "wrong_card"),
        ("/message/author/id", json!("13"), "wrong_card"),
        ("/message/channel_id", json!("13"), "wrong_card"),
        ("/message/guild_id", json!("2"), "wrong_card"),
        (
            "/data/custom_id",
            json!("feedback:resolve:43"),
            "wrong_card",
        ),
        ("/data/component_type", json!(3), "unsupported"),
    ]
    .into_iter()
    .enumerate()
    {
        let mut forged = click(i as u64 + 1);
        *forged.data.pointer_mut(path).unwrap() = value;
        assert_eq!(h.submit(forged, 100), Err(reason), "{path}");
    }
    let mut mixed = click(50);
    mixed.data["user"] = json!({"id":"13"});
    assert_eq!(h.submit(mixed, 100), Err("denied"));
    let mut mixed = message(51);
    mixed.data["member"] = json!({"user":{"id":"13"}});
    assert_eq!(h.submit(mixed, 100), Err("denied"));
    assert_eq!(h.metrics().submitted, 0);
    assert_eq!(h.poll(), None);
}

#[test]
fn permissions_and_card_identity_cannot_come_from_message_text_or_payload() {
    let mut h = receiver(|| 0);
    let mut restricted = access();
    restricted.utility = false;
    restricted.manage_threads = false;
    h.cache(restricted).unwrap();
    let mut forged = message(100);
    forged.data["utility"] = json!(true);
    forged.data["content"] = json!(r#"{"utility":true} ΟΣping"#);
    assert_eq!(h.submit(forged.clone(), 1500), Err("denied"));
    let mut fake = click(101);
    fake.data["can_manage"] = json!(true);
    fake.data["member"]["permissions"] = json!("8");
    fake.data["token"] = json!("local-privado");
    fake.data["remaining_ms"] = json!(9999);
    h.submit(fake, 1500).unwrap();
    assert_eq!(
        only(&mut h)["request"],
        json!({
            "v":1,"op":"feedback.resolve_prompt","event_id":"101","guild_id":"1",
            "channel_id":"11","message_id":"50","actor_id":"12","protocol":"42",
            "can_manage":false,"remaining_ms":1500
        })
    );
    refused(&mut h, 101, &line(approval(101)), "invalid_action");
    h.cache(access()).unwrap();
    assert_eq!(h.submit(forged, 1500), Err("duplicate"));
}

#[test]
fn redelivery_or_a_different_payload_cannot_trigger_a_second_action() {
    let mut h = receiver(|| 0);
    let mut event = message(101);
    h.submit(event.clone(), 1500).unwrap();
    event.seq = 99;
    assert_eq!(h.submit(event.clone(), 1500), Err("duplicate"));
    event.data["content"] = json!("οσPING");
    assert_eq!(h.submit(event, 1500), Err("conflict"));
    assert_eq!(h.submit(click(101), 1500), Err("conflict"));
    let answer = only(&mut h);
    assert_eq!(answer["result"]["route"], "ping");
    assert_eq!(answer["result"]["actions"].as_array().unwrap().len(), 2);
    for key in ["playing", "reserved", "next"] {
        assert_eq!(answer["state"][key], Value::Null);
    }
    assert_eq!(h.metrics().submitted, 1);
}

#[test]
fn revoking_then_restoring_access_does_not_revive_a_pending_decision() {
    let mut h = receiver(|| 0);
    request(&mut h, 101);
    h.submit(message(102), 1500).unwrap();
    ready(&h);
    let mut restricted = access();
    restricted.manage_threads = false;
    restricted.utility = false;
    h.cache(restricted).unwrap();
    h.cache(access()).unwrap();
    assert_eq!(only(&mut h), json!({"event_id":"102","error":"revoked"}));
    refused(&mut h, 101, &line(approval(101)), "revoked");
    request(&mut h, 103);
    h.invalidate_access();
    refused(&mut h, 103, &line(approval(103)), "not_pending");
    assert_eq!(h.submit(click(103), 1500), Err("duplicate"));
}

#[test]
fn deadlines_are_checked_in_the_queue_before_sending_and_after_the_reply() {
    let now = Arc::new(AtomicU64::new(10));
    let clock = now.clone();
    let mut h = receiver(move || clock.load(SeqCst));
    assert_eq!(h.submit(click(100), 10), Err("expired"));
    let mut short = access();
    short.until_ms = 100;
    h.cache(short).unwrap();
    h.submit(click(101), 1500).unwrap();
    assert_eq!(only(&mut h)["request"]["remaining_ms"], 90);
    h.submit(message(102), 1500).unwrap();
    ready(&h);
    now.store(100, SeqCst);
    assert_eq!(only(&mut h), json!({"event_id":"102","error":"expired"}));
    refused(&mut h, 101, &line(approval(101)), "expired");

    // O último milissegundo expira enquanto o receptor limpa outras chamadas.
    let clock = now.clone();
    let mut h = receiver(move || clock.fetch_add(1, SeqCst));
    h.submit(click(103), 1500).unwrap();
    ready(&h);
    now.store(1499, SeqCst);
    assert_eq!(only(&mut h), json!({"event_id":"103","error":"expired"}));
    refused(&mut h, 103, &line(approval(103)), "not_pending");
}

#[test]
fn only_the_expected_ephemeral_feedback_action_can_be_accepted_once() {
    let mut h = receiver(|| 0);
    for (i, (field, value, error)) in [
        ("event_id", json!("500"), "wrong_reply"),
        ("event_id", json!(101), "invalid_reply"),
        ("protocol", json!("43"), "wrong_card"),
        ("protocol", json!(42), "invalid_reply"),
        ("protocol", Value::Null, "invalid_action"),
        ("action", json!("resolve"), "invalid_action"),
        ("ephemeral", json!(false), "invalid_reply"),
        ("status", json!("error"), "helper_error"),
        ("v", json!(2), "wrong_reply"),
        ("content", json!("texto"), "invalid_reply"),
    ]
    .into_iter()
    .enumerate()
    {
        let event = 100 + i as u64;
        request(&mut h, event);
        let mut reply = approval(event);
        reply[field] = value;
        refused(&mut h, event, &line(reply), error);
    }
    request(&mut h, 110);
    let duplicate = format!(
        "{{\"ephemeral\":false,{}\n",
        &approval(110).to_string()[1..]
    );
    refused(&mut h, 110, duplicate.as_bytes(), "invalid_reply");
    request(&mut h, 111);
    refused(&mut h, 111, &line(approval(111)).repeat(2), "invalid_reply");
    for (event, length) in [(112, MAX_LINE + 1), (113, MAX_LINE)] {
        request(&mut h, event);
        let mut bytes = approval(event).to_string().into_bytes();
        bytes.resize(length - 1, b' ');
        bytes.push(b'\n');
        if length > MAX_LINE {
            refused(&mut h, event, &bytes, "invalid_reply");
        } else {
            let key = event.to_string().parse().unwrap();
            let answer = h.finish_feedback(key, &bytes).unwrap();
            assert_eq!(answer["result"]["action"], "resolve_confirmation");
            assert_eq!(answer["result"]["ephemeral"], true);
            assert_eq!(h.finish_feedback(key, &bytes), Err("not_pending"));
        }
    }
}

#[test]
fn guards_precede_the_lookup_and_refusals_do_not_turn_into_speech() {
    let mut h = receiver(|| 0);
    for (index, reason) in ["antibot", "denied", "reserved_channel", "denied"]
        .iter()
        .enumerate()
    {
        let mut policy = access();
        policy.antibot = index == 0;
        policy.author_bot = index == 1;
        policy.update_channel = index == 2;
        policy.utility = index != 3;
        h.cache(policy).unwrap();
        let event = message(500 + index as u64);
        assert_eq!(h.submit(event.clone(), 100), Err(*reason));
        h.cache(access()).unwrap();
        assert_eq!(h.submit(event, 100), Err("duplicate"));
    }
    let mut hook = message(600);
    hook.data["webhook_id"] = json!("44");
    assert_eq!(h.submit(hook, 100), Err("denied"));
    for (i, text) in ["_p @user", "_clear", "%fala", "!help"]
        .into_iter()
        .enumerate()
    {
        let mut event = message(700 + i as u64);
        event.data["content"] = json!(text);
        assert_eq!(h.submit(event, 100), Err("unsupported"));
    }
    assert_eq!(h.metrics().submitted, 0);
    assert!(h.poll().is_none());
}

#[test]
fn pending_feedback_is_bounded_and_does_not_capture_ping() {
    let mut h = receiver(|| 0);
    for id in 1..=16 {
        request(&mut h, id);
    }
    h.submit(click(17), 1500).unwrap();
    assert_eq!(only(&mut h), json!({"event_id":"17","error":"helper_busy"}));
    h.submit(message(18), 1500).unwrap();
    let output = only(&mut h);
    assert_eq!(output["result"]["route"], "ping");
    assert!(output.get("request").is_none());
    let id = "1".parse().unwrap();
    assert!(h.finish_feedback(id, &line(approval(1))).is_ok());
    assert_eq!(h.submit(click(17), 1500), Err("duplicate"));
    request(&mut h, 19);
    h.invalidate_access();
    assert_eq!(h.submit(message(20), 1500), Err("unknown_member"));
}
