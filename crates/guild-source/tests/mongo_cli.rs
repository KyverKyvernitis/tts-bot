//! Fronteira do executável. Estes casos não precisam de um servidor MongoDB.
use serde_json::Value;
use std::{
    io::Write,
    process::{Command, Output, Stdio},
};

fn executable() -> Command {
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_bot-mongo"));
    cmd.env_clear();
    cmd
}

fn feed(input: &[u8]) -> Output {
    let mut bot = executable()
        .args(["--port", "1"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let mut writer = bot.stdin.take().unwrap();
    std::thread::scope(|scope| {
        // Drenar simultaneamente as respostas para não bloquear um pipe cheio.
        scope.spawn(move || {
            let _ = writer.write_all(input);
        });
        bot.wait_with_output().unwrap()
    })
}

#[test]
fn accepts_only_one_local_port_and_never_echoes_the_argument() {
    for args in [
        vec![],
        vec!["--replay"],
        vec!["--port", "0"],
        vec!["--port", "+1"],
        vec!["--port", "65536"],
        vec!["--port", "27017", "--port", "2"],
        vec!["--port", "mongodb://example.invalid/privado"],
        vec!["--uri", "mongodb://example.invalid/privado"],
    ] {
        let out = executable().args(args).output().unwrap();
        assert_eq!(out.status.code(), Some(2));
        assert!(out.stdout.is_empty());
        assert!(!String::from_utf8(out.stderr).unwrap().contains("privado"));
    }
}

const STATUS: &str = "{\"guild_id\":\"9007199254740993\",\"op\":\"status\"}\n";

#[test]
fn invalid_envelopes_stop_before_any_subsequent_operation() {
    for line in [
        r#"{"guild_id":1,"op":"observe","records":[]}"#,
        r#"{"guild_id":1,"op":"refresh","records":null}"#,
        r#"{"guild_id":1,"op":"reconfirm","trusted":true}"#,
        r#"{"guild_id":1,"op":"reconfirm","op":"status"}"#,
        r#"{"guild_id":1,"guild_\u0069d":2,"op":"status"}"#,
        r#"{"guild_id":"01","op":"observe"}"#,
        r#"{"guild_id":1,"op":"status"} {}"#,
        "[1,2]",
        "{",
    ] {
        let out = feed(format!("{STATUS}{line}\n{STATUS}").as_bytes());
        assert_eq!(out.status.code(), Some(1), "{line}");
        assert_eq!(out.stdout.split(|&b| b == b'\n').count(), 2);
        let reply: Value = serde_json::from_slice(&out.stdout).unwrap();
        assert_eq!(reply["guild_id"], "9007199254740993");
        assert_eq!(reply["ok"], true);
    }
}

#[test]
fn bounds_input_and_preserves_domain_errors_in_order() {
    let mut event = b"{\"op\":\"refresh\",\"guild_id\":1}".to_vec();
    event.resize(256 * 1024 - 1, b' ');
    event.push(b'\n');
    let mut input = event.clone();
    input.extend_from_slice(STATUS.as_bytes());
    let out = feed(&input);
    assert!(out.status.success());
    let replies: Vec<_> = serde_json::Deserializer::from_slice(&out.stdout)
        .into_iter::<Value>()
        .map(Result::unwrap)
        .collect();
    assert_eq!(replies.len(), 2);
    assert_eq!(replies[0]["error"], "unavailable");
    assert_eq!(replies[1]["ok"], true);

    event.insert(0, b' ');
    event.extend_from_slice(STATUS.as_bytes());
    let out = feed(&event);
    assert_eq!(out.status.code(), Some(1));
    assert!(out.stdout.is_empty());
}

#[test]
fn a_session_limit_cannot_be_reset_between_lines() {
    let mut line = STATUS.trim_end().as_bytes().to_vec();
    line.resize(256 * 1024 - 1, b' ');
    line.push(b'\n');
    let mut input = line.repeat(64);
    input.extend_from_slice(STATUS.as_bytes());
    let out = feed(&input);
    assert_eq!(out.status.code(), Some(1));
    assert_eq!(String::from_utf8(out.stdout).unwrap().lines().count(), 64);
}
