//! Ensaio reproduzível sem Python. O mesmo fluxo pode ser entregue a
//! `bot --replay < crates/bot/tests/ping/full.ndjson` a partir da raiz.
use serde_json::{json, Value};
use std::fs::File;
use std::process::Command;

#[test]
fn full_ping_uses_lowercase_of_the_complete_alias_and_python_whitespace() {
    let mut lab = bot::Replay::default();
    let initial = lab
        .step(json!({
            "op":"observe", "guild_id":1,
            "records":[{"guild_id":1, "dashboard_revision":7, "bot_prefix":"ΟΣ"}]
        }))
        .unwrap();
    assert_eq!(initial["ok"], true);
    for (index, (text, valid)) in [
        ("ΟΣping", true),
        ("οσPING", true),
        ("οςping", false),
        ("\u{1c}\u{1d}ΟΣping\u{1e}\u{1f}", true),
        ("ΟΣp\u{1c}ing", false),
    ]
    .into_iter()
    .enumerate()
    {
        let reply = lab
            .step(json!({
                "op":"command", "guild_id":1,
                "command":{
                    "bot_id":10, "channel_id":11, "actor_id":12, "event_id":index + 1,
                    "utility":true, "now_ms":1, "deadline_ms":10,
                    "input":{"kind":"message", "content":text}, "ping":{"ack_elapsed_us":500}
                }
            }))
            .unwrap();
        assert_eq!(reply["ok"], valid, "{text:?}");
        assert_eq!(reply["state"], initial["state"]);
        if valid {
            assert_eq!(reply["result"]["actions"][1]["kind"], "edit");
        } else {
            assert_eq!(reply["error"], "unsupported");
        }
    }
}

#[test]
fn refresh_and_slash_share_the_panel_but_not_the_acknowledgement() {
    let input = File::open(concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/tests/ping/full.ndjson"
    ))
    .unwrap();
    let out = Command::new(env!("CARGO_BIN_EXE_bot"))
        .arg("--replay")
        .env_clear()
        .stdin(input)
        .output()
        .unwrap();
    assert!(out.status.success() && out.stderr.is_empty());
    let replies: Vec<Value> = std::str::from_utf8(&out.stdout)
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    assert_eq!(replies.len(), 8);
    for (index, reply) in replies.iter().enumerate() {
        assert_eq!(reply["guild_id"], "1");
        assert_eq!(reply["ok"], !matches!(index, 3 | 6));
        assert_eq!(reply["state"], replies[0]["state"]);
    }
    assert_eq!(
        replies[1]["result"],
        json!({"route":"ping", "revision":7, "ephemeral":false})
    );
    assert_eq!(replies[3]["error"], "unsupported");
    assert_eq!(replies[6]["error"], "duplicate");
    let panel = json!([{
        "type":17, "accent_color":0xf1c40f, "spoiler":false,
        "components":[
            {"type":10, "content":"## 🏓 Pong!\n🟡 **Meio Instável**\n-# Tempo de resposta um pouco alto"},
            {"type":14, "divider":true, "spacing":1},
            {"type":10, "content":concat!(
                "**Conexão**\n📡 **Ping** `indisponível` · ⚡ **Resposta** `700 ms` 🟡\n",
                "🔄 **EventLoop** `indisponível` · 🗄️ **DB** `on`\n\n**Sistema & TTS**\n",
                "⏱️ **Ativo** `1m` · 🧠 **RAM** `indisponível`\n🖥️ **CPU** `indisponível`\n",
                "🌐 **Servidores:** `1` • `1` usando o bot em call"
            )}
        ]
    }]);
    assert_eq!(
        replies[4]["result"]["actions"],
        json!([
            {"kind":"send", "ok":true, "flags":32768, "allowed_mentions":{"parse":[]},
             "components":[{"type":17, "accent_color":0x5865f2, "spoiler":false,
                            "components":[{"type":10, "content":"## 🏓 Medindo…"}]}]},
            {"kind":"edit", "ok":true, "flags":32768, "components":panel}
        ])
    );
    assert_eq!(
        replies[5]["result"]["actions"],
        json!([
            {"kind":"defer", "ok":true, "thinking":true, "ephemeral":true},
            {"kind":"edit_original", "ok":true, "flags":32768, "content":null,
             "embeds":[], "attachments":[], "components":panel}
        ])
    );
    let recovery = &replies[7]["result"]["actions"];
    assert_eq!(recovery[1]["ok"], false);
    assert_eq!(
        recovery[2],
        json!({
            "kind":"followup", "ok":true, "ephemeral":true, "flags":32832,
            "allowed_mentions":{"parse":[]}, "components":panel
        })
    );
}
