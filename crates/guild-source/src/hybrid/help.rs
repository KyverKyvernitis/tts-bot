//! O módulo Python só conhece o assunto e a origem já autorizados.
//! Não repassar o frame, permissões brutas, credenciais ou texto alheio.
use super::{Access, BotSession, GuildId, Result, Source};
use serde_json::{json, Value};

pub(super) struct Card {
    pub source: &'static str,
    prefix: String,
    subject: Option<String>,
}

pub(super) fn resolve<S: Source>(
    session: &mut BotSession<S>,
    access: &Access,
    bot: GuildId,
    event: u64,
    input: Value,
    now: u64,
    deadline: u64,
) -> Result<Card> {
    // Mesma sessão, imagem do painel e despacho de aliases usados pelo replay.
    let prefix = session
        .bot_prefix(access.guild_id)
        .ok_or("unavailable")?
        .to_owned();
    let reply = session
        .step(json!({"op":"command","guild_id":access.guild_id,
        "command":{"bot_id":bot,"actor_id":access.actor_id,"channel_id":access.channel_id,
        "event_id":event.to_string(),"utility":access.utility,"now_ms":now,
        "deadline_ms":deadline,"input":input}}))
        .map_err(|_| "invalid_command")?;
    if reply["ok"] != true || reply["result"]["route"] != "help" {
        return Err(match reply["error"].as_str() {
            Some("denied") => "denied",
            Some("command_limit") => "command_limit",
            Some("expired") => "expired",
            _ => "unsupported",
        });
    }
    let (source, subject) = if input["kind"] == "slash" {
        ("slash", input["subject"].as_str().map(str::to_owned))
    } else {
        // extract_prefixed_argument fatia o texto original pelo número de
        // caracteres do alias configurado, inclusive após expansão Unicode.
        let space = |c: char| c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c);
        let raw = input["content"]
            .as_str()
            .ok_or("invalid_message")?
            .trim_matches(space);
        let subject =
            if bot::python_lowercase(raw) == bot::python_lowercase(&format!("{prefix}help")) {
                None
            } else {
                let tail: String = raw.chars().skip(prefix.chars().count() + 4).collect();
                let text = tail.trim_matches(space);
                (!text.is_empty()).then(|| text.to_owned())
            };
        ("prefix", subject)
    };
    bot::validate_help_arguments(&prefix, subject.as_deref())?;
    Ok(Card {
        source,
        prefix,
        subject,
    })
}

impl Card {
    pub fn request(self, access: &Access, event: u64, remaining: u64) -> Value {
        json!({"v":1,"op":"help.open","event_id":event.to_string(),"actor_id":access.actor_id,
            "guild_id":access.guild_id,"channel_id":access.channel_id,"bot_prefix":self.prefix,
            "source":self.source,"subject":self.subject,"remaining_ms":remaining})
    }
}

#[cfg(unix)]
pub(super) fn finish(access: &Access, event: u64, source: &str, line: &[u8]) -> Result<Value> {
    let raw = crate::gateway::decode_line(line).map_err(|_| "invalid_reply")?;
    let mut reply = bot::runtime::validate_help(
        raw,
        &event.to_string(),
        &access.actor_id.to_string(),
        source,
    )?;
    let slash = source == "slash";
    let delivery = json!({"kind":if slash{"edit_original"}else{"send"},"flags":32768,
        "allowed_mentions":{"parse":[]},"components":reply["components"].take()});
    // Ações propostas no laboratório. A remoção da mensagem de origem
    // depende do sucesso do envio e não admite outro ID vindo da cog.
    let actions = if slash {
        vec![
            json!({"kind":"defer","ephemeral":true,"thinking":true}),
            delivery,
        ]
    } else {
        vec![
            delivery,
            json!({"kind":"delete_source","message_id":event.to_string(),"after_send":true}),
        ]
    };
    Ok(
        json!({"event_id":event.to_string(),"result":{"route":"help","ephemeral":slash,
        "actor_id":access.actor_id,"guild_id":access.guild_id,"channel_id":access.channel_id,"actions":actions}}),
    )
}

#[cfg(not(unix))]
pub(super) fn finish(_: &Access, _: u64, _: &str, _: &[u8]) -> Result<Value> {
    Err("unsupported")
}
