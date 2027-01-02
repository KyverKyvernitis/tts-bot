//! #59 · O mesmo par NDJSON usado na prova da Utility em Python.
#![cfg(unix)]

use bot::legacy::{
    FeedbackRequest, HelpAccess, HelpAction, HelpRequest, HelpSource, LegacyBridge, LegacyError,
    MAX_LINE,
};
use serde_json::{json, Value};

const PAIR: &str = include_str!("legacy/help.ndjson");

fn fixture() -> (&'static str, &'static str) {
    let mut lines = PAIR.split_inclusive('\n');
    let pair = (lines.next().unwrap(), lines.next().unwrap());
    assert!(lines.next().is_none());
    pair
}

fn line(value: &Value) -> Vec<u8> {
    let mut bytes = serde_json::to_vec(value).unwrap();
    bytes.push(b'\n');
    bytes
}

fn request() -> HelpRequest {
    HelpRequest::parse(fixture().0.as_bytes()).unwrap()
}

fn grant() -> HelpAccess {
    HelpAccess::new("1", "11", "12", "_", true)
}

fn issue(access: &HelpAccess) -> HelpRequest {
    let mut req = request();
    req.encode(access).unwrap();
    req
}

fn validate(reply: &[u8]) -> Result<HelpAction, LegacyError> {
    let access = grant();
    issue(&access).validate(reply, &access)
}

fn invalid(bytes: &[u8]) {
    assert_eq!(validate(bytes).unwrap_err(), LegacyError::InvalidResponse);
}

#[test]
fn pair_keeps_the_card_but_only_rust_builds_the_destination() {
    let access = grant();
    let mut req = request();
    assert_eq!(req.event_id(), "201");
    assert_eq!(req.source(), HelpSource::Slash);
    let encoded = req.encode(&access).unwrap();
    assert_eq!(encoded.last(), Some(&b'\n'));
    let mut sent: Value = serde_json::from_slice(&encoded).unwrap();
    assert!((1..=1500).contains(&sent["remaining_ms"].as_u64().unwrap()));
    sent["remaining_ms"] = json!(1500);
    assert_eq!(sent, serde_json::from_str::<Value>(fixture().0).unwrap());
    let action = req
        .validate(fixture().1.as_bytes(), &access.clone())
        .unwrap();
    let reply: Value = serde_json::from_str(fixture().1).unwrap();
    assert_eq!(serde_json::to_value(&action).unwrap(), reply);
    assert_eq!(
        serde_json::to_value(action.into_delivery().unwrap()).unwrap(),
        json!({
            "event_id":"201","guild_id":"1","channel_id":"11","actor_id":"12",
            "source":"slash","flags":32832,
            "allowed_mentions":{"parse":[],"replied_user":false},
            "components":reply["components"]
        })
    );
}

#[test]
fn prefix_uses_public_components_only() {
    let (input, output) = fixture();
    let mut req = HelpRequest::parse(input.replace("slash", "prefix").as_bytes()).unwrap();
    assert_eq!(req.source(), HelpSource::Prefix);
    let access = grant();
    req.encode(&access).unwrap();
    let output = output
        .replace("slash", "prefix")
        .replace("\"ephemeral\":true", "\"ephemeral\":false");
    let delivery = req
        .validate(output.as_bytes(), &access)
        .unwrap()
        .into_delivery()
        .unwrap();
    let actual = serde_json::to_value(delivery).unwrap();
    assert_eq!(actual["flags"], 32768);
    assert_eq!(actual["source"], "prefix");
    assert_eq!(actual["allowed_mentions"]["parse"], json!([]));
}

#[test]
fn strict_envelope_and_unicode_limits() {
    let mut original: Value = serde_json::from_str(fixture().0).unwrap();
    for (key, value) in [
        ("v", json!(true)),
        ("op", json!("feedback.resolve_prompt")),
        ("guild_id", json!("01")),
        ("actor_id", json!(12)),
        ("event_id", json!("0")),
        ("channel_id", json!("18446744073709551616")),
        ("source", json!({"slash":null})),
        ("source", json!("Slash")),
        ("bot_prefix", json!("")),
        ("bot_prefix", json!("Ω".repeat(33))),
        ("bot_prefix", json!("\u{a0}")),
        ("bot_prefix", json!("{\n")),
        ("subject", json!(["ping"])),
        ("subject", json!("🐾".repeat(101))),
        ("subject", json!("a\u{80}b")),
        ("remaining_ms", json!(3001)),
        ("remaining_ms", json!(-1)),
        ("remaining_ms", json!(1.5)),
        ("can_manage", json!(true)),
        ("action", json!("help_card")),
        ("function", json!("ping")),
    ] {
        let mut bad = original.clone();
        bad[key] = value;
        assert_eq!(
            HelpRequest::parse(&line(&bad)).unwrap_err(),
            LegacyError::InvalidRequest,
            "{key}"
        );
    }
    for key in original.as_object().unwrap().keys() {
        let mut without = original.clone();
        without.as_object_mut().unwrap().remove(key);
        assert!(HelpRequest::parse(&line(&without)).is_err(), "{key}");
    }
    original["subject"] = Value::Null;
    original["remaining_ms"] = json!(3000);
    original["bot_prefix"] = json!("🐾".repeat(32));
    original["actor_id"] = json!(u64::MAX.to_string());
    HelpRequest::parse(&line(&original)).unwrap();
    original["subject"] = json!("Ω".repeat(100));
    HelpRequest::parse(&line(&original)).unwrap();
}

#[test]
fn an_exchange_has_one_emission_and_one_grant() {
    let valid = fixture().1.as_bytes();
    let access = grant();
    assert_eq!(
        request().validate(valid, &access).unwrap_err(),
        LegacyError::InvalidResponse
    );
    let mut req = issue(&access);
    assert_eq!(req.encode(&access).unwrap_err(), LegacyError::Duplicate);
    assert_eq!(
        req.validate(valid, &grant()).unwrap_err(),
        LegacyError::Denied
    );
    let pending = issue(&access);
    access.revoke();
    assert_eq!(
        pending.validate(valid, &grant()).unwrap_err(),
        LegacyError::Denied
    );
    assert_eq!(request().encode(&access).unwrap_err(), LegacyError::Denied);
}

#[test]
fn revocation_is_observed_at_response_delivery_and_serialization() {
    let access = grant();
    let valid = fixture().1.as_bytes();
    let pending = issue(&access);
    let action = issue(&access).validate(valid, &access).unwrap();
    let out = issue(&access)
        .validate(valid, &access)
        .unwrap()
        .into_delivery()
        .unwrap();
    access.clone().revoke();
    assert_eq!(
        pending.validate(valid, &access).unwrap_err(),
        LegacyError::Denied
    );
    assert!(serde_json::to_vec(&out).is_err());
    assert!(serde_json::to_vec(&action).is_err());
    assert_eq!(action.into_delivery().unwrap_err(), LegacyError::Denied);
}

#[test]
fn admission_is_independent_of_the_payload() {
    for access in [
        HelpAccess::new("2", "11", "12", "_", true),
        HelpAccess::new("1", "22", "12", "_", true),
        HelpAccess::new("1", "11", "22", "_", true),
        HelpAccess::new("1", "11", "12", "?", true),
        HelpAccess::new("1", "11", "12", "_", false),
    ] {
        assert_eq!(request().encode(&access).unwrap_err(), LegacyError::Denied);
    }
    let zero = fixture().0.replace("1500", "0");
    assert_eq!(
        HelpRequest::parse(zero.as_bytes())
            .unwrap()
            .encode(&grant())
            .unwrap_err(),
        LegacyError::Expired
    );
}

#[test]
fn framing_duplicates_and_size_apply_before_decoding() {
    let (req, answer) = fixture();
    for bytes in [
        req.replacen('{', r#"{"v":1,"#, 1).into_bytes(),
        PAIR.as_bytes().to_vec(),
        vec![b'{', 0xff, b'}'],
        vec![b' '; MAX_LINE],
    ] {
        assert_eq!(
            HelpRequest::parse(&bytes).unwrap_err(),
            LegacyError::InvalidRequest
        );
    }
    let mut bound = vec![b' '; MAX_LINE - req.len()];
    bound.extend_from_slice(req.as_bytes());
    HelpRequest::parse(&bound).unwrap();
    bound.insert(0, b' ');
    assert!(HelpRequest::parse(&bound).is_err());
    invalid(answer.trim_end().as_bytes());
    invalid(answer.repeat(2).as_bytes());
    invalid(answer.replacen('{', r#"{"v":1,"#, 1).as_bytes());
    invalid(
        answer
            .replacen(r#""type":17"#, r#""type":17,"type":17"#, 1)
            .as_bytes(),
    );
    invalid(
        answer
            .replacen(
                r#""disabled":false"#,
                r#""disabled":false,"disabled":false"#,
                1,
            )
            .as_bytes(),
    );
    invalid(&[b'{', 0xff, b'}', b'\n']);
    let mut bound = vec![b' '; MAX_LINE - answer.len()];
    bound.extend_from_slice(answer.as_bytes());
    validate(&bound).unwrap();
    bound.insert(0, b' ');
    invalid(&bound);
}

#[test]
fn reply_can_neither_select_a_route_nor_change_the_audience() {
    let reply: Value = serde_json::from_str(fixture().1).unwrap();
    for (key, value) in [
        ("source", json!({"slash":null})),
        ("source", json!("prefix")),
        ("ephemeral", json!(false)),
        ("event_id", json!("202")),
        ("actor_id", json!("13")),
        ("guild_id", json!("1")),
        ("channel_id", json!("11")),
        ("action", json!("resolve_confirmation")),
        ("token", json!("x")),
        ("actions", json!([])),
        ("flags", json!(32768)),
        ("allowed_mentions", json!({"parse":["users"]})),
        ("status", json!("error")),
        ("v", json!(2)),
        ("code", json!("busy")),
    ] {
        let mut other = reply.clone();
        other[key] = value;
        invalid(&line(&other));
    }
}

#[test]
fn nested_components_are_closed_maps_with_bound_controls() {
    let reply: Value = serde_json::from_str(fixture().1).unwrap();
    for (path, value) in [
        ("/0/type", json!(1)),
        ("/0/spoiler", json!(true)),
        ("/0/accent_color", json!(16777216)),
        ("/0/accent_color", json!([])),
        ("/0/components/0", json!([10, "texto"])),
        ("/0/components/1/spacing", json!(2)),
        ("/0/components/2/content", json!("a".repeat(4000))),
        ("/0/components/2/content", json!("\u{7f}")),
        ("/1/components/0/options/0/value", json!("category:staff")),
        (
            "/1/components/0/custom_id",
            json!("help:v1:slash:99:0:area"),
        ),
        ("/1/components/0/max_values", json!(2)),
        (
            "/2/components/0/custom_id",
            json!("help:v1:prefix:12:0:close"),
        ),
        ("/2/components/0/emoji/id", json!("4")),
        (
            "/2/components/1/custom_id",
            json!("help:v1:slash:12:1:home"),
        ),
        ("/2/components/2/url", json!("https://example.invalid/")),
        ("/2/components/2/style", json!(1)),
    ] {
        let mut other = reply.clone();
        *other["components"].pointer_mut(path).unwrap() = value;
        assert_eq!(
            validate(&line(&other)).unwrap_err(),
            LegacyError::InvalidResponse,
            "{path}"
        );
    }
    let mut extra = reply.clone();
    extra["components"][0]["components"][0]["action"] = json!("edit");
    invalid(&line(&extra));
    for path in [
        "",
        "/1/components",
        "/2/components",
        "/1/components/0/options",
    ] {
        let mut other = reply.clone();
        let array = other["components"]
            .pointer_mut(path)
            .unwrap()
            .as_array_mut()
            .unwrap();
        array.push(array[0].clone());
        invalid(&line(&other));
    }
}

#[test]
fn failure_is_terminal_and_does_not_carry_an_action() {
    for err in [
        LegacyError::ModuleUnavailable,
        LegacyError::Expired,
        LegacyError::Busy,
        LegacyError::Internal,
        LegacyError::InvalidRequest,
    ] {
        let mut failure = json!({"v":1,"event_id":"201","status":"error","code":err.code()});
        assert_eq!(validate(&line(&failure)).unwrap_err(), err);
        failure["action"] = json!("help_card");
        invalid(&line(&failure));
    }
    invalid(&line(
        &json!({"v":1,"event_id":"201","status":"error","code":"retry"}),
    ));
    invalid(&line(
        &json!({"v":1,"event_id":"202","status":"error","code":"busy"}),
    ));
}

fn bridge() -> LegacyBridge {
    let absent = std::env::temp_dir()
        .join(format!("missing-help-{}-59", std::process::id()))
        .join("s");
    LegacyBridge::new(absent, 8).unwrap()
}

fn click() -> FeedbackRequest {
    FeedbackRequest::parse(&line(&json!({
        "v":1,"op":"feedback.resolve_prompt","event_id":"201","guild_id":"1","channel_id":"11",
        "actor_id":"12","message_id":"50","can_manage":true,"remaining_ms":1500,"protocol":"42"
    })))
    .unwrap()
}

#[test]
fn uncertain_help_cannot_be_replayed_as_feedback_or_a_different_topic() {
    let b = bridge();
    let access = grant();
    assert_eq!(
        b.submit_help(request(), &access)
            .unwrap()
            .wait()
            .unwrap_err(),
        LegacyError::Unavailable
    );
    assert_eq!(
        b.submit_help(request(), &access).unwrap_err(),
        LegacyError::Duplicate
    );
    let other = HelpRequest::parse(fixture().0.replace("ping", "join").as_bytes()).unwrap();
    assert_eq!(
        b.submit_help(other, &access).unwrap_err(),
        LegacyError::Conflict
    );
    assert_eq!(b.submit(click()).unwrap_err(), LegacyError::Conflict);
    assert_eq!(b.stats().attempts, 1);
    let reverse = bridge();
    assert_eq!(
        reverse.resolve(click()).unwrap_err(),
        LegacyError::Unavailable
    );
    assert_eq!(
        reverse.submit_help(request(), &access).unwrap_err(),
        LegacyError::Conflict
    );
    assert_eq!(reverse.stats().attempts, 1);
}

#[test]
fn denied_and_previously_issued_requests_never_reach_the_socket() {
    let access = grant();
    let b = bridge();
    assert_eq!(
        b.submit_help(issue(&access), &access).unwrap_err(),
        LegacyError::Duplicate
    );
    assert_eq!(b.stats().attempts, 0);
    let b = bridge();
    access.revoke();
    assert_eq!(
        b.submit_help(request(), &access).unwrap_err(),
        LegacyError::Denied
    );
    assert_eq!(
        b.submit_help(request(), &grant()).unwrap_err(),
        LegacyError::Duplicate
    );
    assert_eq!(b.submit(click()).unwrap_err(), LegacyError::Conflict);
    assert_eq!(b.stats().attempts, 0);
}
