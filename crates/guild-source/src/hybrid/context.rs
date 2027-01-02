//! O Gateway entrega dados de eventos. Só o provedor de contexto alimenta o cache.
use super::Result;
use crate::gateway::{Dispatch, DispatchKind};
use osaka_store::GuildId;
use serde::{Deserialize, Deserializer};
use serde_json::{json, Value};

pub(super) type Key = (u64, u64, u64);

fn decimal<'de, D: Deserializer<'de>>(input: D) -> std::result::Result<GuildId, D::Error> {
    String::deserialize(input)?
        .parse()
        .map_err(serde::de::Error::custom)
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Card {
    #[serde(deserialize_with = "decimal")]
    pub message_id: GuildId,
    pub protocol: String,
}

impl Card {
    // A #26 usa "42". A cog gera FDB-{number:06d}. Preserve a forma literal.
    pub(super) fn valid(&self) -> bool {
        if let Some(number) = self.protocol.strip_prefix("FDB-") {
            return number
                .parse::<u64>()
                .is_ok_and(|n| n > 0 && format!("{n:06}") == number);
        }
        self.protocol.parse::<GuildId>().is_ok()
    }
}

/// Permissões efetivas e vínculo do cartão, resolvidos fora do texto e de d.
/// Cada entrada vale somente para um membro, em um canal de uma guilda.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Access {
    #[serde(deserialize_with = "decimal")]
    pub guild_id: GuildId,
    #[serde(deserialize_with = "decimal")]
    pub channel_id: GuildId,
    #[serde(deserialize_with = "decimal")]
    pub actor_id: GuildId,
    pub until_ms: u64,
    pub antibot: bool,
    pub author_bot: bool,
    pub update_channel: bool,
    pub utility: bool,
    #[serde(default)]
    pub bot_owner: bool,
    #[serde(default)]
    pub guild_owner: bool,
    #[serde(default)]
    pub administrator: bool,
    #[serde(default)]
    pub manage_guild: bool,
    #[serde(default)]
    pub manage_messages: bool,
    #[serde(default)]
    pub manage_threads: bool,
    pub card: Option<Card>,
}

pub(super) fn id(value: &Value) -> Result<GuildId> {
    value
        .as_str()
        .ok_or("invalid_id")?
        .parse()
        .map_err(|_| "invalid_id")
}

pub(super) fn key(dispatch: &Dispatch) -> Result<Key> {
    let d = &dispatch.data;
    let actor = match dispatch.kind {
        DispatchKind::MessageCreate => id(&d["author"]["id"])?,
        DispatchKind::InteractionCreate => id(&d["member"]["user"]["id"])?,
    };
    for other in [d.get("user"), d.get("author"), d["member"].get("user")]
        .into_iter()
        .flatten()
    {
        if id(&other["id"])? != actor || other.get("bot").is_some_and(|v| v != false) {
            return Err("denied");
        }
    }
    let guild = id(&d["guild_id"])?;
    guild.to_bson_long().map_err(|_| "invalid_id")?;
    Ok((guild.get(), id(&d["channel_id"])?.get(), actor.get()))
}

pub(super) enum Route {
    Ping(Value),
    Help(Value),
    Feedback,
}

impl Access {
    pub(super) fn key(&self) -> Key {
        (
            self.guild_id.get(),
            self.channel_id.get(),
            self.actor_id.get(),
        )
    }

    pub(super) fn can_manage(&self) -> bool {
        // cogs/feedback/cog.py::_can_manage_feedback. Kick Members sozinho não basta.
        self.bot_owner
            || self.guild_owner
            || self.administrator
            || self.manage_guild
            || self.manage_messages
            || self.manage_threads
    }

    pub(super) fn resolve(&self, event: Dispatch, bot: GuildId, help: bool) -> Result<Route> {
        let d = &event.data;
        if self.antibot {
            return Err("antibot");
        }
        if self.actor_id == bot || self.author_bot || !d["webhook_id"].is_null() {
            return Err("denied");
        }
        let ping = |input| {
            if self.utility {
                Ok(Route::Ping(input))
            } else {
                Err("denied")
            }
        };
        if event.kind == DispatchKind::MessageCreate {
            if self.update_channel {
                return Err("reserved_channel");
            }
            let content = d["content"].as_str().ok_or("invalid_message")?;
            // Pré-filtro do listener Python. O Replay compara o alias inteiro
            // com o prefixo lido do Store. Nenhuma recusa vira captura de voz.
            let text = content.trim_end_matches(|c: char| {
                c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
            });
            if help
                && text
                    .trim_start_matches(|c: char| {
                        c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
                    })
                    .split(' ')
                    .next()
                    .is_some_and(|s| bot::python_lowercase(s).ends_with("help"))
            {
                if !self.utility {
                    return Err("denied");
                }
                return Ok(Route::Help(json!({"kind":"message","content":content})));
            }
            if !bot::python_lowercase(text).ends_with("ping") {
                return Err("unsupported");
            }
            return ping(json!({"kind":"message","content":content}));
        }
        if id(&d["application_id"])? != bot {
            return Err("wrong_application");
        }
        let data = &d["data"];
        match d["type"].as_u64() {
            Some(2)
                if help
                    && data["name"] == "help"
                    && data["type"] == 1
                    && data.get("custom_id").is_none() =>
            {
                if !self.utility {
                    return Err("denied");
                }
                let subject = match data.get("options").map(|v| v.as_array().map(Vec::as_slice)) {
                    None | Some(Some([])) => None,
                    Some(Some([option]))
                        if option["type"] == 3
                            && option["name"] == "assunto"
                            && option.as_object().is_some_and(|o| o.len() == 3) =>
                    {
                        Some(
                            option["value"]
                                .as_str()
                                .filter(|v| !v.is_empty() && v.chars().count() <= 4000)
                                .ok_or("invalid_subject")?,
                        )
                    }
                    _ => return Err("invalid_subject"),
                };
                Ok(Route::Help(
                    json!({"kind":"slash","name":"help","subject":subject}),
                ))
            }
            Some(2)
                if data["name"] == "ping"
                    && data["type"] == 1
                    && data
                        .get("options")
                        .is_none_or(|v| v.as_array().is_some_and(Vec::is_empty))
                    && data.get("custom_id").is_none() =>
            {
                ping(json!({"kind":"slash","name":"ping"}))
            }
            Some(3) if data["component_type"] == 2 && data.get("name").is_none() => {
                let card = self.card.as_ref().ok_or("unknown_card")?;
                let msg = &d["message"];
                if id(&msg["id"])? != card.message_id
                    || data["custom_id"] != format!("feedback:resolve:{}", card.protocol)
                    || msg
                        .get("guild_id")
                        .is_some_and(|v| id(v) != Ok(self.guild_id))
                    || msg
                        .get("channel_id")
                        .is_some_and(|v| id(v) != Ok(self.channel_id))
                    || msg.get("author").is_some_and(|v| id(&v["id"]) != Ok(bot))
                {
                    return Err("wrong_card");
                }
                Ok(Route::Feedback)
            }
            _ => Err("unsupported"),
        }
    }
}
