//! Abertura de ajuda v1. Só o provedor de contexto pode conceder acesso.
//! O trabalhador só pode devolver o cartão. A entrega é formada no núcleo.
mod components;

use self::components::Components;
use super::{remaining, wire, LegacyError, MAX_LINE};
use serde::{Deserialize, Deserializer, Serialize, Serializer};
use std::{
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    time::{Duration, Instant},
};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum HelpSource {
    Prefix,
    Slash,
}

// Somente strings. Um enum derivado também aceitaria {"slash": null}.
impl<'de> Deserialize<'de> for HelpSource {
    fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        match String::deserialize(d)?.as_str() {
            "prefix" => Ok(Self::Prefix),
            "slash" => Ok(Self::Slash),
            _ => Err(serde::de::Error::custom("origem inválida")),
        }
    }
}

impl HelpSource {
    fn name(self) -> &'static str {
        match self {
            Self::Prefix => "prefix",
            Self::Slash => "slash",
        }
    }
}

#[derive(Debug)]
struct Grant {
    guild: String,
    channel: String,
    actor: String,
    prefix: String,
    active: AtomicBool,
}

/// O receptor cria a concessão com dados de seu cache autenticado. Invalidar
/// antes de substituir as permissões, a sessão, o canal ou o prefixo.
/// Reativação cria outra concessão e não libera pedidos da anterior.
#[derive(Debug, Clone)]
pub struct HelpAccess(Arc<Grant>);

impl HelpAccess {
    pub fn new(guild: &str, channel: &str, actor: &str, prefix: &str, utility: bool) -> Self {
        Self(Arc::new(Grant {
            guild: guild.to_owned(),
            channel: channel.to_owned(),
            actor: actor.to_owned(),
            prefix: prefix.to_owned(),
            active: AtomicBool::new(utility),
        }))
    }

    pub fn revoke(&self) {
        self.0.active.store(false, Ordering::Release);
    }

    fn check(&self) -> Result<(), LegacyError> {
        if self.0.active.load(Ordering::Acquire) {
            Ok(())
        } else {
            Err(LegacyError::Denied)
        }
    }
}

// Um null explícito abre o índice. A omissão do campo não é v1.
fn subject<'de, D: Deserializer<'de>>(d: D) -> Result<Option<String>, D::Error> {
    Option::deserialize(d)
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Open {
    v: u8,
    op: String,
    event_id: String,
    guild_id: String,
    channel_id: String,
    actor_id: String,
    bot_prefix: String,
    source: HelpSource,
    #[serde(deserialize_with = "subject")]
    subject: Option<String>,
    remaining_ms: u64,
}

#[derive(Debug)]
pub struct HelpRequest {
    prompt: Open,
    // Liga a resposta ao mesmo contexto concedido na única emissão permitida.
    issued: Option<HelpAccess>,
    pub(in crate::legacy) deadline: Instant,
}

impl HelpRequest {
    /// Analisa diretamente a linha do receptor. Nunca use o conteúdo livre da
    /// mensagem como autorização ou como um pedido serializado.
    pub fn parse(bytes: &[u8]) -> Result<Self, LegacyError> {
        let start = Instant::now();
        let body = bytes.strip_suffix(b"\n").unwrap_or(bytes);
        let invalid = LegacyError::InvalidRequest;
        if body.len() >= MAX_LINE || !wire::object(body) {
            return Err(invalid);
        }
        let p: Open = serde_json::from_slice(body).map_err(|_| invalid)?;
        if p.v != 1
            || p.op != "help.open"
            || ![&p.event_id, &p.guild_id, &p.channel_id, &p.actor_id]
                .iter()
                .all(|s| wire::decimal(s))
            || !(1..=32).contains(&p.bot_prefix.chars().count())
            || p.bot_prefix
                .chars()
                .any(|c| c.is_control() || c.is_whitespace())
            || p.subject
                .as_ref()
                .is_some_and(|s| s.chars().count() > 100 || s.chars().any(char::is_control))
            || p.remaining_ms > wire::MAX_ACK_MS
        {
            return Err(invalid);
        }
        let deadline = start + Duration::from_millis(p.remaining_ms);
        Ok(Self {
            prompt: p,
            issued: None,
            deadline,
        })
    }

    pub fn event_id(&self) -> &str {
        &self.prompt.event_id
    }

    pub fn source(&self) -> HelpSource {
        self.prompt.source
    }

    pub(super) fn identity(&self) -> wire::Identity {
        let p = &self.prompt;
        wire::Identity::Help {
            guild: p.guild_id.clone(),
            channel: p.channel_id.clone(),
            actor: p.actor_id.clone(),
            source: p.source,
            prefix: p.bot_prefix.clone(),
            subject: p.subject.clone(),
        }
    }

    pub(super) fn authorize(&self, access: &HelpAccess) -> Result<(), LegacyError> {
        let p = &self.prompt;
        let ctx = &access.0;
        if p.guild_id != ctx.guild
            || p.channel_id != ctx.channel
            || p.actor_id != ctx.actor
            || p.bot_prefix != ctx.prefix
        {
            return Err(LegacyError::Denied);
        }
        access.check()
    }

    pub(super) fn ready(&self, access: &HelpAccess) -> Result<(), LegacyError> {
        if self.issued.is_some() {
            return Err(LegacyError::Duplicate);
        }
        self.authorize(access)
    }

    /// Para o transporte do supervisor, desconta a espera sem renovar o prazo.
    /// A admissão e a prevenção de reentrega continuam no dono da conexão.
    pub fn encode(&mut self, access: &HelpAccess) -> Result<Vec<u8>, LegacyError> {
        self.ready(access)?;
        let ms = remaining(self.deadline)?.as_millis() as u64;
        if ms == 0 {
            return Err(LegacyError::Expired);
        }
        self.prompt.remaining_ms = ms;
        let mut output = serde_json::to_vec(&self.prompt).map_err(|_| LegacyError::Internal)?;
        output.push(b'\n');
        if output.len() > MAX_LINE {
            return Err(LegacyError::InvalidRequest);
        }
        self.issued = Some(access.clone());
        Ok(output)
    }

    /// Valida uma resposta completa, também no transporte de par anônimo.
    /// Consome o pedido mesmo em erro. Nunca reenviar uma resposta incerta.
    pub fn validate(self, bytes: &[u8], access: &HelpAccess) -> Result<HelpAction, LegacyError> {
        let body = bytes
            .strip_suffix(b"\n")
            .ok_or(LegacyError::InvalidResponse)?;
        self.validate_body(body, access)
    }

    // O leitor do socket já conferiu LF e EOF. O par anônimo passa uma
    // linha inteira para validate, sem precisar encerrar a conexão.
    pub(super) fn validate_body(
        self,
        body: &[u8],
        access: &HelpAccess,
    ) -> Result<HelpAction, LegacyError> {
        remaining(self.deadline)?;
        let issued = self.issued.as_ref().ok_or(LegacyError::InvalidResponse)?;
        if !Arc::ptr_eq(&issued.0, &access.0) {
            return Err(LegacyError::Denied);
        }
        self.authorize(access)?;
        let err = LegacyError::InvalidResponse;
        if body.len() >= MAX_LINE || !wire::object(body) {
            return Err(err);
        }
        let reply: Reply = serde_json::from_slice(body).map_err(|_| err)?;
        let p = self.prompt;
        match reply {
            Reply::Card(card)
                if card.v == 1
                    && card.status == "ok"
                    && card.action == "help_card"
                    && card.event_id == p.event_id
                    && card.actor_id == p.actor_id
                    && card.source == p.source
                    && card.ephemeral == (p.source == HelpSource::Slash) =>
            {
                card.components.check(p.source, &p.actor_id)?;
                let action = HelpAction {
                    card,
                    access: access.clone(),
                    deadline: self.deadline,
                };
                action.check()?;
                Ok(action)
            }
            Reply::Failure {
                v: 1,
                event_id,
                status,
                code,
            } if event_id == p.event_id && status == "error" => Err(match code.as_str() {
                "invalid_request" => LegacyError::InvalidRequest,
                "module_unavailable" => LegacyError::ModuleUnavailable,
                "expired" => LegacyError::Expired,
                "internal" => LegacyError::Internal,
                "busy" => LegacyError::Busy,
                _ => err,
            }),
            _ => Err(err),
        }
    }
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Card {
    v: u8,
    event_id: String,
    status: String,
    action: String,
    actor_id: String,
    source: HelpSource,
    ephemeral: bool,
    components: Components,
}

#[derive(Deserialize)]
#[serde(untagged, deny_unknown_fields)]
enum Reply {
    Card(Box<Card>),
    Failure {
        v: u8,
        event_id: String,
        status: String,
        code: String,
    },
}

/// A serialização direta é o recibo do laboratório. Chame into_delivery na
/// saída real para conferir novamente o prazo e a concessão do receptor.
#[derive(Debug)]
pub struct HelpAction {
    card: Box<Card>,
    access: HelpAccess,
    deadline: Instant,
}

impl Serialize for HelpAction {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        self.check().map_err(serde::ser::Error::custom)?;
        self.card.serialize(serializer)
    }
}

impl HelpAction {
    pub(super) fn check(&self) -> Result<(), LegacyError> {
        remaining(self.deadline)?;
        self.access.check()
    }

    /// Único destino possível, construído de dados locais. Não aceita token,
    /// texto avulso, menções habilitadas ou um alvo vindo do auxiliar.
    pub fn into_delivery(self) -> Result<HelpDelivery, LegacyError> {
        self.check()?;
        Ok(HelpDelivery(self))
    }
}

/// Mantém a concessão até o instante da serialização, inclusive se a
/// entrega ficou aguardando na saída do receptor.
#[derive(Debug)]
pub struct HelpDelivery(HelpAction);

impl Serialize for HelpDelivery {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        self.0.check().map_err(serde::ser::Error::custom)?;
        let ctx = &self.0.access.0;
        let card = &self.0.card;
        Output {
            event_id: &card.event_id,
            guild_id: &ctx.guild,
            channel_id: &ctx.channel,
            actor_id: &ctx.actor,
            source: card.source,
            flags: (1 << 15) | if card.ephemeral { 1 << 6 } else { 0 },
            allowed_mentions: NoMentions {
                parse: [],
                replied_user: false,
            },
            components: &card.components,
        }
        .serialize(serializer)
    }
}

#[derive(Debug, Serialize)]
struct NoMentions {
    parse: [(); 0],
    replied_user: bool,
}

#[derive(Serialize)]
struct Output<'a> {
    event_id: &'a str,
    guild_id: &'a str,
    channel_id: &'a str,
    actor_id: &'a str,
    source: HelpSource,
    flags: u32,
    allowed_mentions: NoMentions,
    components: &'a Components,
}
