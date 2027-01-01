//! Despacho de utilidades no ensaio. O receptor fornece identidade,
//! permissão e prazo separadamente do conteúdo da mensagem.
use crate::ping;
use osaka_discord::{
    Authorization, Destination, Dispatcher, Evidence, Identity, Input, Permissions, Refusal,
};
use osaka_store::{GuildDocument, GuildId};
use serde::{Deserialize, Deserializer};
use serde_json::{json, Value};
use std::{collections::HashMap, hash::BuildHasher};

const EVENT_LIMIT: usize = 4096;

// A mesma representação decimal exata usada pelo Store para IDs do Discord.
fn snowflake<'de, D: Deserializer<'de>>(source: D) -> Result<u64, D::Error> {
    GuildId::deserialize(source).map(GuildId::get)
}

#[derive(Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub(crate) struct Command {
    #[serde(deserialize_with = "snowflake")]
    bot_id: u64,
    #[serde(deserialize_with = "snowflake")]
    channel_id: u64,
    #[serde(deserialize_with = "snowflake")]
    actor_id: u64,
    #[serde(deserialize_with = "snowflake")]
    event_id: u64,
    utility: bool,
    // Autorização efetiva informada pelo receptor simulado, fora do texto.
    #[serde(default)]
    can_clear: bool,
    now_ms: u64,
    deadline_ms: u64,
    input: Body,
    // O receptor opta pela resposta completa. O texto nunca fornece métricas.
    #[serde(skip)]
    ping: Option<Box<ping::Request>>,
}

impl<'de> Deserialize<'de> for Command {
    fn deserialize<D: Deserializer<'de>>(source: D) -> Result<Self, D::Error> {
        // Só a chave explícita habilita o ping completo. A representação
        // compacta anterior não ganha um novo argumento posicional.
        let mut fields = Value::deserialize(source)?;
        let request = fields.as_object_mut().and_then(|m| m.remove("ping"));
        let ping = request
            .map(|raw| ping::parse(&fields["input"], raw))
            .transpose()
            .map_err(serde::de::Error::custom)?;
        let mut command = Self::deserialize(fields).map_err(serde::de::Error::custom)?;
        command.ping = ping;
        Ok(command)
    }
}

impl Command {
    pub(super) fn clear_id(&self) -> String {
        format!("discord:{}:{}", self.bot_id, self.event_id)
    }
}

#[derive(Deserialize, Hash)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
enum Body {
    Message {
        content: String,
    },
    Slash {
        name: String,
        subject: Option<String>,
    },
}

#[derive(Default)]
pub(crate) struct Commands {
    seen: HashMap<(u64, u64, u64), Seen>,
}

struct Seen {
    identity: Identity,
    input: u64,
    clear_revision: Option<u64>,
}

fn clear_route(revision: u64) -> Value {
    json!({"route": "clear", "revision": revision})
}

impl Commands {
    pub(crate) fn dispatch(
        &mut self,
        guild: GuildId,
        doc: Option<&GuildDocument>,
        event: &Command,
    ) -> Result<Value, &'static str> {
        let id = Identity {
            bot_id: event.bot_id,
            guild_id: guild.get(),
            channel_id: event.channel_id,
            actor_id: event.actor_id,
            event_id: event.event_id,
        };
        // O Dispatcher toma texto emprestado durante uma linha. Entre linhas,
        // só a chave impede reexecução. O resumo distingue conflitos sem reter texto.
        let key = (id.bot_id, id.guild_id, id.event_id);
        let input = self.seen.hasher().hash_one(&event.input);
        if let Some(prior) = self.seen.get(&key) {
            if prior.identity != id || prior.input != input {
                return Err("conflict");
            }
            // Uma resposta perdida recupera o recibo da limpeza original,
            // inclusive se o prefixo já mudou. Recusas continuam consumidas.
            return prior
                .clear_revision
                .filter(|_| event.ping.is_none())
                .map(clear_route)
                .ok_or("duplicate");
        }
        if self.seen.len() >= EVENT_LIMIT {
            return Err("command_limit");
        }
        // Uma recusa também consome o evento, mesmo se a permissão mudar.
        let receipt = self.seen.entry(key).or_insert(Seen {
            identity: id,
            input,
            clear_revision: None,
        });
        let doc = doc.filter(|d| d.guild_id == guild).ok_or("unavailable")?;
        if let Body::Message { content } = &event.input {
            // O controle TTS verifica o prefixo isolado e depois o alias
            // inteiro. Em grego o sigma pode mudar entre as duas conversões.
            let text = ping::trim_message(content).to_lowercase();
            let prefix = doc.bot_prefix();
            if text.starts_with(&prefix.to_lowercase())
                && text == format!("{prefix}clear").to_lowercase()
            {
                if event.ping.is_some() {
                    return Err("unsupported");
                }
                if event.now_ms >= event.deadline_ms {
                    return Err("expired");
                }
                if !event.can_clear {
                    return Err("denied");
                }
                receipt.clear_revision = Some(doc.dashboard_revision);
                return Ok(clear_route(doc.dashboard_revision));
            }
        }
        let mut prefix = doc.bot_prefix();
        let alias;
        let input = match &event.input {
            Body::Message { content } => {
                let mut text = content.as_str();
                if event.ping.is_some() {
                    // Python converte o alias inteiro. O sigma de ΟΣping,
                    // por exemplo, muda se o prefixo for convertido isolado.
                    alias = format!("{prefix}ping").to_lowercase();
                    prefix = alias.strip_suffix("ping").unwrap_or(prefix);
                    text = ping::trim_message(text);
                }
                Input::Message {
                    content: text,
                    reply_to: None,
                }
            }
            Body::Slash { name, subject } => Input::Slash {
                name,
                subject: subject.as_deref(),
            },
        };
        let auth = Authorization {
            identity: id,
            dashboard_revision: doc.dashboard_revision,
            deadline_ms: event.deadline_ms,
            prefix,
            permissions: Permissions {
                utility: event.utility,
                ..Permissions::default()
            },
            voice_channel_id: None,
            evidence: Evidence::None,
        };
        let dispatch = Dispatcher::default()
            .dispatch(id, input, auth, event.now_ms)
            .map_err(|reason| match reason {
                Refusal::Expired => "expired",
                Refusal::Denied => "denied",
                _ => "unsupported",
            })?;
        let (route, ephemeral) = match dispatch.destination {
            Destination::Ping { ephemeral } => ("ping", ephemeral),
            Destination::Help { ephemeral, .. } if event.ping.is_none() => ("help", ephemeral),
            _ => return Err("unsupported"),
        };
        let mut reply = json!({
            "route": route,
            "ephemeral": ephemeral,
            "revision": dispatch.dashboard_revision,
        });
        if let Some(ping) = &event.ping {
            reply["actions"] =
                ping.actions(ephemeral, id.bot_id, event.now_ms, dispatch.deadline_ms)?;
        }
        Ok(reply)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn guild(id: u64) -> GuildDocument {
        GuildDocument::from_records([json!({
            "guild_id": id, "dashboard_revision": 7, "bot_prefix": "!"
        })])
        .unwrap()
    }

    fn send(
        commands: &mut Commands,
        doc: &GuildDocument,
        event: &Command,
    ) -> Result<Value, &'static str> {
        commands.dispatch(doc.guild_id, Some(doc), event)
    }

    fn sample() -> Value {
        json!({
            "bot_id": "10", "channel_id": 11, "actor_id": "12",
            "event_id": "9007199254740993", "utility": true,
            "now_ms": 3, "deadline_ms": 10,
            "input": {"kind": "message", "content": "!ping"}
        })
    }

    #[test]
    fn routes_only_utilities_with_the_current_prefix_and_no_content_echo() {
        let mut commands = Commands::default();
        let mut event: Command = serde_json::from_value(sample()).unwrap();
        let doc = guild(1);
        assert_eq!(event.event_id, 9007199254740993);
        assert_eq!(
            send(&mut commands, &doc, &event).unwrap(),
            json!({"route":"ping","ephemeral":false,"revision":7})
        );
        event.event_id += 1;
        event.input = Body::Message {
            content: "_help".into(),
        };
        assert_eq!(send(&mut commands, &doc, &event), Err("unsupported"));
        event.event_id += 1;
        event.input = Body::Slash {
            name: "help".into(),
            subject: Some("private".into()),
        };
        assert_eq!(
            send(&mut commands, &doc, &event).unwrap(),
            json!({"route":"help","ephemeral":true,"revision":7})
        );
    }

    #[test]
    fn a_refusal_or_success_consumes_only_the_original_guild_event() {
        let mut commands = Commands::default();
        let mut event: Command = serde_json::from_value(sample()).unwrap();
        let doc = guild(1);
        event.utility = false;
        assert_eq!(send(&mut commands, &doc, &event), Err("denied"));
        event.utility = true;
        assert_eq!(send(&mut commands, &doc, &event), Err("duplicate"));
        assert!(send(&mut commands, &guild(2), &event).is_ok());
        assert_eq!(send(&mut commands, &guild(2), &event), Err("duplicate"));
        event.actor_id += 1;
        assert_eq!(send(&mut commands, &doc, &event), Err("conflict"));
        event.actor_id -= 1;
        event.input = Body::Message {
            content: "!help".into(),
        };
        assert_eq!(send(&mut commands, &doc, &event), Err("conflict"));
        event.event_id += 1;
        event.now_ms = event.deadline_ms;
        assert_eq!(send(&mut commands, &doc, &event), Err("expired"));
    }

    #[test]
    fn limit_never_evicts_a_receipt_for_an_earlier_event() {
        let mut commands = Commands::default();
        let mut event: Command = serde_json::from_value(sample()).unwrap();
        let doc = guild(1);
        for id in 1..=EVENT_LIMIT as u64 {
            event.event_id = id;
            assert!(send(&mut commands, &doc, &event).is_ok());
        }
        event.event_id += 1;
        assert_eq!(send(&mut commands, &doc, &event), Err("command_limit"));
        event.event_id = 1;
        assert_eq!(send(&mut commands, &doc, &event), Err("duplicate"));
    }

    #[test]
    fn rejects_ambiguous_ids_and_permissions_in_the_body() {
        for bad in [
            json!(0),
            json!("01"),
            json!(3.0),
            json!("18446744073709551616"),
        ] {
            let mut event = sample();
            event["event_id"] = bad;
            assert!(serde_json::from_value::<Command>(event).is_err());
        }
        let mut event = sample();
        event["input"]["utility"] = json!(true);
        assert!(serde_json::from_value::<Command>(event).is_err());
    }
}
