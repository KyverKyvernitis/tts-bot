//! A chave da chamada vem do núcleo, independentemente da linha do auxiliar.
use super::{Access, Result};
use serde::Deserialize;
use serde_json::{json, Value};

pub(super) fn request(ctx: &Access, event: u64, remaining_ms: u64) -> Value {
    let card = ctx.card.as_ref().expect("cartão validado");
    json!({
        "v":1, "op":"feedback.resolve_prompt", "event_id":event.to_string(),
        "guild_id":ctx.guild_id, "channel_id":ctx.channel_id, "actor_id":ctx.actor_id,
        "message_id":card.message_id, "protocol":card.protocol,
        "can_manage":ctx.can_manage(), "remaining_ms":remaining_ms
    })
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Reply {
    v: u8,
    event_id: String,
    status: String,
    action: Option<String>,
    ephemeral: Option<bool>,
    protocol: Option<String>,
    code: Option<String>,
}

// Consumir uma única linha, rejeitando chaves repetidas. Nunca encaminhar
// texto, componentes ou instruções arbitrárias vindas do auxiliar.
pub(super) fn validate(ctx: &Access, event: u64, line: &[u8]) -> Result<Value> {
    let raw = crate::gateway::decode_line(line).map_err(|_| "invalid_reply")?;
    let reply: Reply = serde_json::from_value(raw).map_err(|_| "invalid_reply")?;
    if reply.v != 1 || reply.event_id != event.to_string() {
        return Err("wrong_reply");
    }
    if reply.status == "error" {
        return Err("helper_error");
    }
    if reply.status != "ok" || reply.ephemeral != Some(true) || reply.code.is_some() {
        return Err("invalid_reply");
    }
    let protocol = &ctx.card.as_ref().ok_or("wrong_card")?.protocol;
    if reply.protocol.as_ref().is_some_and(|p| p != protocol) {
        return Err("wrong_card");
    }
    let action = match reply.action.as_deref() {
        Some("resolve_confirmation") if ctx.can_manage() && reply.protocol.is_some() => {
            "resolve_confirmation"
        }
        Some("denied") => "denied",
        Some("unavailable") => "unavailable",
        _ => return Err("invalid_action"),
    };
    Ok(json!({"event_id":event.to_string(),"result":{
        "route":"feedback","action":action,"ephemeral":true,"protocol":protocol,
        "actor_id":ctx.actor_id,"guild_id":ctx.guild_id,"channel_id":ctx.channel_id
    }}))
}
