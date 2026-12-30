//! #51. Contraprovas no mesmo consumidor de eventos, sem conexão externa.
use bot::Replay;
use serde_json::{json, Value};
use std::io::Write;
use std::process::{Command, Stdio};

const G: &str = "123456789012345678";
const H: &str = "123456789012345679";
const PRIVATE: &str = "PRIVADO_51";
const BOT: &str = "9007199254740993";

fn event(guild: &str, command: Value) -> Value {
    json!({"guild_id":guild, "op":"command", "command":command})
}

fn ping(id: u64, slash: bool) -> Value {
    let input = if slash {
        json!({"kind":"slash", "name":"ping"})
    } else {
        json!({"kind":"message", "content":"!ping"})
    };
    json!({
        "bot_id":BOT, "channel_id":"123456789012345680", "actor_id":"123456789012345681",
        "event_id":id.to_string(), "utility":true, "now_ms":100, "deadline_ms":10_000,
        "input":input, "ping":{"ack_elapsed_us":444_000}
    })
}

fn compact(mut command: Value) -> Value {
    command.as_object_mut().unwrap().remove("ping");
    command
}

fn accept(lab: &mut Replay, guild: &str, mut request: Value) -> Value {
    request["guild_id"] = json!(guild);
    let reply = lab.step(request).unwrap();
    assert_eq!(reply["ok"], true, "{reply}");
    assert_eq!(reply["guild_id"], guild);
    reply
}

fn setup(lab: &mut Replay, guild: &str, prefix: &str) -> Value {
    let request = json!({"op":"observe","records":[{
        "guild_id":guild, "type":"guild", "bot_prefix":prefix, "atts_prefix":prefix,
        "dashboard_revision":7, "dashboard_section_revisions":{"tts":7},
        "dashboard_changed_sections":["tts"], "tts_last_disabled_revision":0, "tts_enabled":true,
        "tts_voice_channel_id":"123456789012345682", "tts_voice_session_id":PRIVATE,
        "tts_defaults":{"voice":PRIVATE}, "internal":{"token":PRIVATE}
    }]});
    accept(lab, guild, request)["state"].take()
}

fn reject(lab: &mut Replay, guild: &str, command: Value, state: &Value, error: &str) {
    assert_eq!(
        lab.step(event(guild, command)).unwrap(),
        json!({"guild_id":guild, "ok":false, "error":error, "state":state})
    );
}

fn actions(lab: &mut Replay, guild: &str, command: Value, state: &Value) -> Vec<Value> {
    let slash = command["input"]["kind"] == "slash";
    let mut reply = lab.step(event(guild, command)).unwrap();
    let output = reply["result"].to_string();
    for hidden in [
        PRIVATE,
        G,
        H,
        "123456789012345680",
        "123456789012345681",
        "123456789012345682",
        "ack_elapsed_us",
        "voice_clients",
        "worker_id",
        "tts_request_id",
    ] {
        assert!(!output.contains(hidden), "campo interno no ping: {hidden}");
    }
    assert_eq!(reply["ok"], true, "{reply}");
    let actions = reply["result"]
        .as_object_mut()
        .unwrap()
        .remove("actions")
        .unwrap();
    assert_eq!(
        reply,
        json!({
            "guild_id":guild, "ok":true, "state":state,
            "result":{"route":"ping", "revision":7, "ephemeral":slash}
        })
    );
    serde_json::from_value(actions).unwrap()
}

#[test]
fn malformed_input_cannot_supply_authorization_metrics_or_effects() {
    let mut lab = Replay::default();
    let state = setup(&mut lab, G, "!");
    for (key, bad) in [
        ("input", json!({"utility":true})),
        ("input", json!({"ping":{"ack_elapsed_us":1}})),
        ("input", json!({"name":"ping"})),
        ("ping", json!({"content":PRIVATE})),
        ("ping", json!({"actions":[{"kind":"send"}]})),
        ("ping", json!({"metrics":{"mongo_uri":PRIVATE}})),
        ("ping", json!({"metrics":{"voice_clients":[PRIVATE]}})),
        ("ping", json!({"ack_elapsed_us":-1})),
        ("ping", json!({"ack_elapsed_us":"42"})),
        ("ping", json!({"failure":PRIVATE})),
        ("ping", json!({"failure":null})),
        ("ping", json!({"failure":{"ack":null}})),
        ("ping", json!({"metrics":[]})),
        (
            "ping",
            json!({"metrics":{"voice_clients":[{"connected":null}]}}),
        ),
    ] {
        let mut cmd = ping(1, false);
        cmd[key]
            .as_object_mut()
            .unwrap()
            .extend(bad.as_object().unwrap().clone());
        assert!(lab.step(event(G, cmd)).is_err(), "{key}: {bad}");
    }
    // Uma struct derivada com Serde também pode aceitar campos posicionais.
    let positional = json!([BOT,"11","12","1",true,false,100,10_000,
        {"ack_elapsed_us":444_000},{"kind":"message","content":"!ping"}]);
    assert!(lab.step(event(G, positional)).is_err());
    for body in [json!(["message", "!ping"]), json!(["slash", "ping", null])] {
        let mut cmd = ping(1, false);
        cmd["input"] = body;
        assert!(lab.step(event(G, cmd)).is_err());
    }
    for bad in [
        Value::Null,
        json!(true),
        json!({}),
        json!([]),
        json!([444000, {}, null]),
        json!([444000, {}, "edit"]),
    ] {
        let mut cmd = ping(1, false);
        cmd["ping"] = bad;
        assert!(lab.step(event(G, cmd)).is_err());
    }
    for bad in [
        json!("01"),
        json!(0),
        json!("18446744073709551616"),
        json!(3.0),
    ] {
        let mut cmd = ping(1, false);
        cmd["event_id"] = bad;
        assert!(lab.step(event(G, cmd)).is_err());
    }
    assert_eq!(actions(&mut lab, G, ping(1, false), &state).len(), 2);
}

#[test]
fn bad_envelope_stops_the_cli_without_echoing_a_secret_or_the_next_action() {
    let mut bad = ping(1, true);
    bad["ping"]["metrics"] = json!({"token":PRIVATE});
    let mut child = Command::new(env!("CARGO_BIN_EXE_bot"))
        .arg("--replay")
        .env_clear()
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let input = format!(
        "{}\n{}\n",
        event(G, bad),
        json!({"op":"status","guild_id":G})
    );
    child
        .stdin
        .take()
        .unwrap()
        .write_all(input.as_bytes())
        .unwrap();
    let out = child.wait_with_output().unwrap();
    assert_eq!(out.status.code(), Some(1));
    assert!(out.stdout.is_empty());
    let diagnostic = String::from_utf8(out.stderr).unwrap();
    assert!(diagnostic.contains("NDJSON"));
    assert!(!diagnostic.contains(PRIVATE));
}

#[test]
fn only_exact_ping_may_use_the_full_response() {
    let mut lab = Replay::default();
    let state = setup(&mut lab, G, "!");
    for (id, text) in [
        "!ping agora",
        "!pingando",
        "!ping\n!clear",
        "!ping\0",
        "!!ping",
        "ping",
        "_ping",
        "!help",
        "!p ping",
        "!ping PRIVADO_51",
    ]
    .iter()
    .enumerate()
    {
        let mut cmd = ping(1 + id as u64, false);
        cmd["input"]["content"] = json!(text);
        reject(&mut lab, G, cmd, &state, "unsupported");
    }
    for (id, (key, value)) in [
        ("subject", ""),
        ("subject", PRIVATE),
        ("name", "help"),
        ("name", "ping agora"),
        ("name", "PING"),
    ]
    .into_iter()
    .enumerate()
    {
        let mut cmd = ping(20 + id as u64, true);
        cmd["input"][key] = json!(value);
        reject(&mut lab, G, cmd, &state, "unsupported");
    }
    let mut cmd = ping(30, false);
    cmd["ping"]["failure"] = json!("followup");
    reject(&mut lab, G, cmd, &state, "unsupported");
    let mut exact = ping(31, false);
    exact["input"]["content"] = json!("\t !PiNg \n");
    assert_eq!(actions(&mut lab, G, exact, &state).len(), 2);
    assert_eq!(accept(&mut lab, G, json!({"op":"status"}))["state"], state);
}

#[test]
fn refusals_are_terminal_even_after_permission_or_clock_changes() {
    for slash in [false, true] {
        let mut lab = Replay::default();
        let unavailable = accept(&mut lab, G, json!({"op":"status"}))["state"].take();
        reject(&mut lab, G, ping(1, slash), &unavailable, "unavailable");
        let state = setup(&mut lab, G, "!");
        reject(&mut lab, G, ping(1, slash), &state, "duplicate");
        for (id, error, now) in [
            (2, "denied", 100),
            (3, "expired", 10_000),
            (4, "expired", 10_001),
        ] {
            let mut denied = ping(id, slash);
            denied["utility"] = json!(error != "denied");
            denied["can_clear"] = json!(true);
            denied["now_ms"] = json!(now);
            reject(&mut lab, G, denied, &state, error);
            reject(&mut lab, G, ping(id, slash), &state, "duplicate");
        }
    }
}

#[test]
fn ack_deadline_uses_microseconds_without_overflow() {
    for slash in [false, true] {
        let mut lab = Replay::default();
        let state = setup(&mut lab, G, "!");
        for (id, elapsed, timely) in [(1, 999, true), (2, 1_000, false), (3, u64::MAX, false)] {
            let mut cmd = ping(id, slash);
            cmd["now_ms"] = json!(u64::MAX - 1);
            cmd["deadline_ms"] = json!(u64::MAX);
            cmd["ping"]["ack_elapsed_us"] = json!(elapsed);
            let steps = actions(&mut lab, G, cmd, &state);
            assert_eq!(steps.len(), if timely { 2 } else { 1 });
            assert_eq!(steps[0]["ok"], timely);
            reject(&mut lab, G, ping(id, slash), &state, "duplicate");
        }
    }
}

#[test]
fn failed_edits_have_one_private_fallback_only_for_slash() {
    for (slash, fault) in [
        (false, "ack"),
        (false, "edit"),
        (true, "ack"),
        (true, "edit"),
        (true, "followup"),
    ] {
        let mut lab = Replay::default();
        let state = setup(&mut lab, G, "!");
        let mut cmd = ping(42, slash);
        cmd["ping"]["failure"] = json!(fault);
        let steps = actions(&mut lab, G, cmd.clone(), &state);
        reject(&mut lab, G, cmd, &state, "duplicate");
        reject(&mut lab, G, ping(42, slash), &state, "duplicate");
        let ack = fault != "ack";
        if slash {
            assert_eq!(
                steps[0],
                json!({"kind":"defer", "ok":ack, "thinking":true, "ephemeral":true})
            );
        } else {
            assert_eq!(steps[0]["kind"], "send");
            assert_eq!(steps[0]["ok"], ack);
            assert_eq!(steps[0]["allowed_mentions"], json!({"parse":[]}));
            assert!(!steps[0].to_string().contains("Pong!"));
        }
        if !ack {
            assert_eq!(steps.len(), 1);
            continue;
        }
        assert_eq!(steps[1]["ok"], false);
        assert_eq!(
            steps[1]["kind"],
            if slash { "edit_original" } else { "edit" }
        );
        assert_eq!(steps.len(), if slash { 3 } else { 2 });
        if slash {
            assert_eq!(
                steps[2],
                json!({
                    "kind":"followup", "ok":fault != "followup", "flags":32832,
                    "ephemeral":true, "allowed_mentions":{"parse":[]},
                    "components":steps[1]["components"]
                })
            );
        }
    }
}

#[test]
fn mode_and_measurement_changes_do_not_authorize_a_second_reply() {
    let mut lab = Replay::default();
    let state = setup(&mut lab, G, "!");
    let other = setup(&mut lab, H, "?");
    let id = 9_007_199_254_740_993;
    let first = ping(id, false);
    let sent = actions(&mut lab, G, first.clone(), &state);
    let mut retry = first.clone();
    retry["event_id"] = json!(id);
    retry["ping"]["metrics"] = json!({"mongo_ok":true, "guild_count":32});
    reject(&mut lab, G, retry, &state, "duplicate");
    reject(&mut lab, G, compact(first.clone()), &state, "duplicate");
    for key in ["actor_id", "channel_id"] {
        let mut different = first.clone();
        different[key] = json!("1");
        reject(&mut lab, G, different, &state, "conflict");
    }
    reject(&mut lab, G, ping(id, true), &state, "conflict");
    let mut independent = first.clone();
    independent["input"]["content"] = json!("?ping");
    independent["ping"]["metrics"] = json!({"mongo_ok":true});
    let second = actions(&mut lab, H, independent.clone(), &other);
    assert_ne!(second, sent);
    reject(&mut lab, H, independent, &other, "duplicate");
    reject(&mut lab, G, first, &state, "duplicate");

    let old = compact(ping(id - 1, false));
    let reply = accept(&mut lab, G, event(G, old));
    assert_eq!(
        reply["result"],
        json!({"route":"ping", "ephemeral":false,"revision":7})
    );
    reject(&mut lab, G, ping(id - 1, false), &state, "duplicate");
}

fn busy(lab: &mut Replay, guild: &str) -> Value {
    setup(lab, guild, "!");
    let entries: Vec<_> = (1..=3)
        .map(|n| {
            json!({
                "token":n, "group":n.to_string(), "signature":format!("{PRIVATE}{n}")
            })
        })
        .collect();
    accept(lab, guild, json!({"op":"admit", "entries":entries}));
    accept(lab, guild, json!({"op":"reserve"}));
    accept(lab, guild, json!({"op":"prepared", "token":1}));
    accept(
        lab,
        guild,
        json!({"op":"first_frame", "token":1, "play":{
            "tts_request_id":PRIVATE, "command_id":"a1",
            "session":{"bot_id":BOT, "worker_id":PRIVATE, "generation":2}
        }}),
    );
    accept(lab, guild, json!({"op":"reserve"}));
    let state = accept(lab, guild, json!({"op":"prepared","token":2}))["state"].take();
    assert_eq!(state["playing"], 1);
    assert_eq!(state["reserved"], 2);
    state
}

#[test]
fn ping_cannot_speak_clear_or_release_a_pending_cancellation() {
    let mut lab = Replay::default();
    let state = busy(&mut lab, G);
    let other = busy(&mut lab, H);
    // O prefixo de ATTS coincide com o do bot nas duas guildas.
    assert_eq!(actions(&mut lab, G, ping(1, false), &state).len(), 2);
    let mut clear = ping(2, false);
    clear["input"]["content"] = json!("!clear");
    clear["can_clear"] = json!(true);
    reject(&mut lab, G, clear.clone(), &state, "unsupported");
    reject(&mut lab, G, compact(clear.clone()), &state, "duplicate");

    // Uma entrega completa não pode recuperar os dados do executor de clear.
    let request = event(H, compact(clear.clone()));
    let cut = accept(&mut lab, H, request.clone());
    let receipt = &cut["result"]["cancellation"];
    assert_eq!(receipt["changed"], true);
    assert_eq!(receipt["discarded"], json!([2, 3]));
    assert!(!cut["state"]["voice_ready"].as_bool().unwrap());
    reject(&mut lab, H, clear, &cut["state"], "duplicate");
    assert_eq!(actions(&mut lab, H, ping(1, true), &cut["state"]).len(), 2);
    let retry = accept(&mut lab, H, request);
    assert_eq!(retry["state"], cut["state"]);
    let mut unchanged = receipt.clone();
    unchanged["changed"] = json!(false);
    assert_eq!(retry["result"]["cancellation"], unchanged);

    assert_eq!(accept(&mut lab, G, json!({"op":"status"}))["state"], state);
    accept(&mut lab, G, json!({"op":"finish","token":1}));
    let next = accept(&mut lab, G, json!({"op":"first_frame","token":2}));
    assert_eq!(next["state"]["playing"], 2);
    assert_eq!(next["state"]["next"], 3);
    assert_eq!(next["state"]["discarded"], json!([]));
    assert_eq!(
        accept(&mut lab, H, json!({"op":"status"}))["state"],
        cut["state"]
    );
    assert_eq!(other, state);
}

#[test]
fn untrusted_avatar_never_reaches_the_public_panel_or_private_recovery() {
    let mut lab = Replay::default();
    let state = setup(&mut lab, G, PRIVATE);
    let path = format!("avatars/{BOT}/0123456789abcdef0123456789abcdef.png");
    let cdn = "https://cdn.discordapp.com";
    let valid = format!("{cdn}/{path}");
    let unsafe_urls = [
        format!("{cdn}.invalid/{path}"),
        format!("{cdn}@example.invalid/{path}"),
        format!("{cdn}/../{path}"),
        format!("{valid}?size=128&token={PRIVATE}"),
        format!("{valid}#{PRIVATE}"),
        format!("{valid}\r\n{PRIVATE}"),
        format!("{cdn}/embed/avatars/6.png"),
        valid.replace(BOT, H),
        format!("{valid}?size=0016"),
        format!("{valid}?size=8192"),
        format!("{cdn}/avatars/{BOT}/{}", PRIVATE.repeat(4_000)),
    ];
    for (i, url) in unsafe_urls.into_iter().enumerate() {
        let slash = i % 2 == 0;
        let mut request = ping(1 + i as u64, slash);
        if slash {
            request["ping"]["failure"] = json!("edit");
        } else {
            request["input"]["content"] = json!(format!("{PRIVATE}ping"));
        }
        request["ping"]["metrics"] = json!({"avatar_url":url});
        let steps = actions(&mut lab, G, request, &state);
        let rendered = steps.last().unwrap()["components"][0]["components"]
            .as_array()
            .unwrap();
        assert_eq!(rendered[0]["type"], 10);
        assert!(!steps
            .iter()
            .any(|action| action.to_string().contains("https://")));
    }
    let mut allowed = ping(99, true);
    allowed["ping"]["metrics"] = json!({"avatar_url":valid});
    let sent = actions(&mut lab, G, allowed, &state);
    assert_eq!(
        sent[1]["components"][0]["components"][0]["accessory"]["media"]["url"],
        valid
    );
}
