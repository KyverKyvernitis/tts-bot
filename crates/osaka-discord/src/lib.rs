//! Despacho offline de eventos de servidor. A autorização e os dados resolvidos
//! vêm do receptor de teste, nunca do texto enviado pelo usuário. Nenhum
//! destino aqui publica comandos, executa uma ação ou abre uma conexão.
#![forbid(unsafe_code)]

mod buckshot;
mod lowercase;
mod members;
pub use buckshot::{Call, Opening, Spin, SpinAttempt};
pub use lowercase::python_lowercase;
pub use members::Member;

use std::collections::{HashMap, HashSet};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Identity {
    pub bot_id: u64,
    pub guild_id: u64,
    pub channel_id: u64,
    pub actor_id: u64,
    /// ID da mensagem ou da interação. O ID do cartão é independente.
    pub event_id: u64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Input<'a> {
    Message {
        content: &'a str,
        reply_to: Option<u64>,
    },
    Slash {
        name: &'a str,
        subject: Option<&'a str>,
    },
    Button {
        message_id: u64,
        custom_id: &'a str,
    },
    BuckshotOpening,
}

/// Resultado de midia_respondida, sem baixar ou inspecionar arquivos.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Media {
    None,
    Audio(u64),
    Video(u64),
    Multiple,
    Inaccessible,
}

/// Dados obtidos no escopo autorizado. Um cartão precisa estar vigente.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Evidence<'a> {
    None,
    /// Todos os candidatos da consulta na guild, antes do desempate.
    Members {
        guild_id: u64,
        query: &'a str,
        members: &'a [Member<'a>],
    },
    Reply {
        channel_id: u64,
        message_id: u64,
        media: Media,
    },
    HelpCard {
        message_id: u64,
        owner_id: u64,
        custom_id: &'a str,
    },
    PendingAction {
        message_id: u64,
        request_id: &'a str,
    },
    Lobby {
        call: Call,
        attempt_id: u64,
    },
}

/// Permissões efetivas para o evento, já considerados autor, antibot,
/// canal, validade do pedido e regras próprias de cada operação.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Permissions {
    pub utility: bool,
    pub panel: bool,
    pub kick_members: bool,
    pub music: bool,
    pub decide_action: bool,
    pub open_lobby: bool,
}

#[derive(Clone, Copy, Debug)]
pub struct Authorization<'a> {
    pub identity: Identity,
    pub dashboard_revision: u64,
    pub deadline_ms: u64,
    pub prefix: &'a str,
    pub permissions: Permissions,
    /// Canal de voz atual do ator, conferido na mesma guild pelo receptor.
    pub voice_channel_id: Option<u64>,
    pub evidence: Evidence<'a>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum VoiceIntent<'a> {
    Search(&'a str),
    Attachment {
        message_id: u64,
        media: Media,
    },
    Buckshot {
        opening_id: u64,
        attempt_id: u64,
        opening: Opening,
    },
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Destination<'a> {
    Ping {
        ephemeral: bool,
    },
    Help {
        subject: Option<&'a str>,
        ephemeral: bool,
    },
    HelpIndex {
        message_id: u64,
    },
    TtsPanel {
        member_id: u64,
    },
    Voice {
        channel_id: u64,
        intent: VoiceIntent<'a>,
    },
    DecideAction {
        message_id: u64,
        request_id: &'a str,
        approve: bool,
    },
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Dispatch<'a> {
    pub identity: Identity,
    pub dashboard_revision: u64,
    pub deadline_ms: u64,
    pub destination: Destination<'a>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Refusal {
    Denied,
    Expired,
    Unsupported,
    InvalidTarget,
    /// Pedir menção ou ID em vez de escolher um dos homônimos.
    AmbiguousTarget,
    MultipleMedia,
    InaccessibleMedia,
    VoiceUnavailable,
    Duplicate,
    Conflict,
}

/// Uma instância por traço sintético. Não simula persistência nem a sessão
/// de voz. Só a primeira entrega autorizada pode produzir uma intenção.
#[derive(Default)]
pub struct Dispatcher<'a> {
    events: HashMap<(u64, u64, u64), (Identity, Input<'a>)>,
    decisions: HashSet<(u64, u64, &'a str)>,
    spins: HashMap<(u64, u64), (SpinAttempt, buckshot::Receipt)>,
}

impl<'a> Dispatcher<'a> {
    pub fn dispatch(
        &mut self,
        id: Identity,
        input: Input<'a>,
        auth: Authorization<'a>,
        now_ms: u64,
    ) -> Result<Dispatch<'a>, Refusal> {
        if id != auth.identity
            || [
                id.bot_id,
                id.guild_id,
                id.channel_id,
                id.actor_id,
                id.event_id,
            ]
            .contains(&0)
        {
            return Err(Refusal::Denied);
        }
        let key = (id.bot_id, id.guild_id, id.event_id);
        if let Some(previous) = self.events.get(&key) {
            return Err(if *previous == (id, input) {
                Refusal::Duplicate
            } else {
                Refusal::Conflict
            });
        }

        // Uma recusa também encerra o evento. Uma segunda entrega depois de
        // liberar a call não pode tocar a abertura que foi descartada.
        self.events.insert(key, (id, input));
        if now_ms >= auth.deadline_ms {
            return Err(Refusal::Expired);
        }
        let destination = match input {
            Input::Message { content, reply_to } => auth.message(content, reply_to)?,
            Input::Slash { name, subject } => auth.utility(name, subject, true)?,
            Input::Button {
                message_id,
                custom_id,
            } => auth.button(message_id, custom_id)?,
            Input::BuckshotOpening => self.opening(auth)?,
        };
        // Duas interações diferentes podem disputar a mesma aprovação.
        if let Destination::DecideAction { request_id, .. } = destination {
            if !self.decisions.insert((id.bot_id, id.guild_id, request_id)) {
                return Err(Refusal::Duplicate);
            }
        }
        Ok(Dispatch {
            identity: id,
            dashboard_revision: auth.dashboard_revision,
            deadline_ms: auth.deadline_ms,
            destination,
        })
    }
}

impl<'a> Authorization<'a> {
    fn utility(
        &self,
        name: &str,
        subject: Option<&'a str>,
        ephemeral: bool,
    ) -> Result<Destination<'a>, Refusal> {
        if !self.permissions.utility {
            return Err(Refusal::Denied);
        }
        match name {
            "ping" if subject.is_none() => Ok(Destination::Ping { ephemeral }),
            "help" => Ok(Destination::Help { subject, ephemeral }),
            _ => Err(Refusal::Unsupported),
        }
    }

    fn message(&self, content: &'a str, reply_to: Option<u64>) -> Result<Destination<'a>, Refusal> {
        // str.strip() do Python inclui estes quatro separadores nas bordas.
        let space = |c: char| c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c);
        let raw = content.trim_matches(space);
        let (alias, argument) = raw.split_once(' ').unwrap_or((raw, ""));
        let alias = python_lowercase(alias);
        // Como em cogs/tts/aliases.py, converter o alias inteiro. Em ΟΣping
        // o sigma vira σ, mas no prefixo ΟΣ isolado viraria ς.
        let name = ["ping", "help", "p"].into_iter().find(|&name| {
            !self.prefix.is_empty()
                && alias.ends_with(name)
                && alias == python_lowercase(&format!("{}{name}", self.prefix))
        });
        let argument = argument.trim_matches(space);
        if let Some(name @ ("ping" | "help")) = name {
            return self.utility(name, (!argument.is_empty()).then_some(argument), false);
        }
        // O painel também passa pelo pré-filtro de cogs/tts/prefix.py.
        // Os listeners de ping e ajuda consultam diretamente os aliases.
        let short = name == Some("p") && alias.starts_with(&python_lowercase(self.prefix));
        if !argument.is_empty() {
            // Resolver antes de autorizar. Uma recusa de edição nunca
            // redireciona uma menção para o atalho global de música.
            if short || alias == "_p" {
                if let Some(member_id) = self.panel_target(argument)? {
                    if !short || !self.permissions.kick_members {
                        return Err(Refusal::Denied);
                    }
                    return self.panel(member_id);
                }
            }
            if alias == "_p" {
                return self.music(VoiceIntent::Search(argument));
            }
            return Err(Refusal::Unsupported);
        }
        if !short {
            return Err(Refusal::Unsupported);
        }
        if let Some(message_id) = reply_to {
            let Evidence::Reply {
                channel_id,
                message_id: resolved,
                media,
            } = self.evidence
            else {
                return Err(Refusal::InaccessibleMedia);
            };
            if message_id == 0 || message_id != resolved || channel_id != self.identity.channel_id {
                return Err(Refusal::InaccessibleMedia);
            }
            match media {
                Media::None => (),
                Media::Multiple => return Err(Refusal::MultipleMedia),
                Media::Inaccessible => return Err(Refusal::InaccessibleMedia),
                Media::Audio(0) | Media::Video(0) => return Err(Refusal::InvalidTarget),
                Media::Audio(_) | Media::Video(_) => {
                    return self.music(VoiceIntent::Attachment { message_id, media });
                }
            }
        }
        self.panel(self.identity.actor_id)
    }

    fn panel(&self, member_id: u64) -> Result<Destination<'a>, Refusal> {
        self.permissions
            .panel
            .then_some(Destination::TtsPanel { member_id })
            .ok_or(Refusal::Denied)
    }

    fn music(&self, intent: VoiceIntent<'a>) -> Result<Destination<'a>, Refusal> {
        if !self.permissions.music {
            return Err(Refusal::Denied);
        }
        Ok(Destination::Voice {
            channel_id: self.voice_channel()?,
            intent,
        })
    }

    fn voice_channel(&self) -> Result<u64, Refusal> {
        self.voice_channel_id
            .filter(|id| *id != 0)
            .ok_or(Refusal::VoiceUnavailable)
    }

    fn button(&self, message_id: u64, custom_id: &str) -> Result<Destination<'a>, Refusal> {
        if message_id == 0 || custom_id.len() > 100 {
            return Err(Refusal::InvalidTarget);
        }
        match self.evidence {
            Evidence::HelpCard {
                message_id: card,
                owner_id,
                custom_id: issued,
            } if self.permissions.utility
                && card == message_id
                && issued == custom_id
                && owner_id == self.identity.actor_id =>
            {
                // O botão "search" antigo volta ao índice (HelpCommandMixin).
                let parts: Vec<_> = custom_id.split(':').collect();
                match parts.as_slice() {
                    ["help", "v1", "slash" | "prefix", owner, "0" | "1", "search"]
                        if *owner == owner_id.to_string() =>
                    {
                        Ok(Destination::HelpIndex { message_id })
                    }
                    _ => Err(Refusal::InvalidTarget),
                }
            }
            Evidence::PendingAction {
                message_id: card,
                request_id,
            } if self.permissions.decide_action && card == message_id && !request_id.is_empty() => {
                let approve = if custom_id == format!("chatbot:action:{request_id}:approve") {
                    true
                } else if custom_id == format!("chatbot:action:{request_id}:reject") {
                    false
                } else {
                    return Err(Refusal::InvalidTarget);
                };
                Ok(Destination::DecideAction {
                    message_id,
                    request_id,
                    approve,
                })
            }
            _ => Err(Refusal::Denied),
        }
    }
}
