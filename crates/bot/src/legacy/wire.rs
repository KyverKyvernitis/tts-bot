//! Contrato v1. O texto do Discord nunca é interpretado como um pedido.
//! Os bytes são produzidos pelo receptor autorizado do núcleo Rust.
use super::LegacyError;
use serde::{Deserialize, Serialize};
use std::time::{Duration, Instant};

/// Inclui o LF. Uma linha de entrada sem LF reserva um byte para o terminador.
pub const MAX_LINE: usize = 64 * 1024;
pub(super) const MAX_ACK_MS: u64 = 3_000;

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Prompt {
    v: u8,
    op: String,
    event_id: String,
    guild_id: String,
    channel_id: String,
    message_id: String,
    actor_id: String,
    protocol: String,
    can_manage: bool,
    remaining_ms: u64,
}

/// Só a identidade fica no recibo. Nova autorização ou novo tempo não
/// transformam uma reentrega em outra interação.
#[derive(PartialEq, Eq)]
pub(super) enum Identity {
    Feedback {
        guild: String,
        channel: String,
        message: String,
        actor: String,
        protocol: String,
    },
    Help {
        guild: String,
        channel: String,
        actor: String,
        source: super::HelpSource,
        prefix: String,
        subject: Option<String>,
    },
}

pub(super) fn decimal(id: &str) -> bool {
    !id.starts_with('0') && id.bytes().all(|b| b.is_ascii_digit()) && id.parse::<u64>().is_ok()
}

fn protocol(value: &str) -> bool {
    // _next_protocol da cog usa largura mínima de seis casas. Não existe
    // equivalência entre uma chave de teste "42" e a chave "FDB-000042".
    match value.strip_prefix("FDB-") {
        None => decimal(value),
        Some(body) => body
            .parse::<u64>()
            .is_ok_and(|n| n > 0 && body == format!("{n:06}")),
    }
}

pub(super) fn object(line: &[u8]) -> bool {
    // Serde também desserializa structs a partir de sequências posicionais.
    line.iter().find(|b| !b.is_ascii_whitespace()) == Some(&b'{') && !line.contains(&b'\n')
}

/// Pedido autenticado pelo receptor. O prazo começa antes da desserialização.
/// Não exponha este formato ao autor da mensagem nem o leia de custom_id.
#[derive(Debug)]
pub struct FeedbackRequest {
    prompt: Prompt,
    pub(super) deadline: Instant,
}

impl FeedbackRequest {
    /// Consome diretamente os bytes JSON do receptor da #56. Passar primeiro
    /// por Value perderia a evidência de campos duplicados.
    pub fn parse(bytes: &[u8]) -> Result<Self, LegacyError> {
        let start = Instant::now();
        let body = bytes.strip_suffix(b"\n").unwrap_or(bytes);
        if body.len() >= MAX_LINE || !object(body) {
            return Err(LegacyError::InvalidRequest);
        }
        let prompt: Prompt =
            serde_json::from_slice(body).map_err(|_| LegacyError::InvalidRequest)?;
        if prompt.v != 1
            || prompt.op != "feedback.resolve_prompt"
            || ![
                &prompt.event_id,
                &prompt.guild_id,
                &prompt.channel_id,
                &prompt.message_id,
                &prompt.actor_id,
            ]
            .iter()
            .all(|s| decimal(s))
            || !protocol(&prompt.protocol)
        {
            return Err(LegacyError::InvalidRequest);
        }
        let deadline = start + Duration::from_millis(prompt.remaining_ms.min(MAX_ACK_MS));
        Ok(Self { prompt, deadline })
    }

    pub fn event_id(&self) -> &str {
        &self.prompt.event_id
    }

    pub(super) fn identity(&self) -> Identity {
        let p = &self.prompt;
        Identity::Feedback {
            guild: p.guild_id.clone(),
            channel: p.channel_id.clone(),
            message: p.message_id.clone(),
            actor: p.actor_id.clone(),
            protocol: p.protocol.clone(),
        }
    }

    pub(super) fn encode(&mut self) -> Result<Vec<u8>, LegacyError> {
        // Descontar espera na fila e conexão. O prazo original do núcleo
        // continua valendo durante a leitura e a retirada do resultado.
        let ms = super::remaining(self.deadline)?.as_millis() as u64;
        if ms == 0 {
            return Err(LegacyError::Expired);
        }
        self.prompt.remaining_ms = ms;
        let mut bytes = serde_json::to_vec(&self.prompt).map_err(|_| LegacyError::Internal)?;
        bytes.push(b'\n');
        Ok(bytes)
    }

    pub(super) fn validate(&self, line: &[u8]) -> Result<FeedbackAction, LegacyError> {
        use LegacyError::InvalidResponse;
        if !object(line) {
            return Err(InvalidResponse);
        }
        // Negar campos desconhecidos inclusive em respostas de erro. Nunca
        // devolver ao receptor texto, código livre ou payload vindo do auxiliar.
        let result: Reply = serde_json::from_slice(line).map_err(|_| InvalidResponse)?;
        match result {
            Reply::Ok {
                v: 1,
                status,
                event_id,
                protocol,
                action,
                ephemeral: true,
            } if status == "ok"
                && event_id == self.prompt.event_id
                && protocol == self.prompt.protocol =>
            {
                let action = match (self.prompt.can_manage, action.as_str()) {
                    (true, "resolve_confirmation") => Action::ResolveConfirmation,
                    (true, "unavailable") => Action::Unavailable,
                    (false, "denied") => Action::Denied,
                    _ => return Err(InvalidResponse),
                };
                Ok(FeedbackAction {
                    v: 1,
                    event_id,
                    status: "ok",
                    action,
                    ephemeral: true,
                    protocol,
                })
            }
            Reply::Error {
                v: 1,
                status,
                event_id,
                code,
            } if status == "error" && event_id == self.prompt.event_id => {
                Err(match code.as_str() {
                    "invalid_request" => LegacyError::InvalidRequest,
                    "expired" => LegacyError::Expired,
                    "busy" => LegacyError::Busy,
                    "internal" => LegacyError::Internal,
                    _ => InvalidResponse,
                })
            }
            _ => Err(InvalidResponse),
        }
    }
}

#[derive(Deserialize)]
#[serde(untagged, deny_unknown_fields)]
enum Reply {
    Ok {
        v: u8,
        event_id: String,
        status: String,
        action: String,
        ephemeral: bool,
        protocol: String,
    },
    Error {
        v: u8,
        event_id: String,
        status: String,
        code: String,
    },
}

/// O transporte de saída pertence ao núcleo. Não há ação de resolver,
/// editar ou excluir um tópico nesta interface.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Action {
    ResolveConfirmation,
    Denied,
    Unavailable,
}

#[derive(Debug, PartialEq, Eq, Serialize)]
pub struct FeedbackAction {
    v: u8,
    pub event_id: String,
    status: &'static str,
    pub action: Action,
    pub ephemeral: bool,
    pub protocol: String,
}
