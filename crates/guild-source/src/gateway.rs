//! Gateway de laboratório. O chamador fornece o relógio monotônico e os
//! frames. Nenhuma etapa consulta o banco, abre conexão ou espera uma resposta.
use serde::de::{DeserializeSeed, Deserializer, Error, MapAccess, SeqAccess, Visitor};
use serde_json::{json, Map, Value};
use std::fmt;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum DispatchKind {
    MessageCreate,
    InteractionCreate,
}

/// Somente dados do evento. Identidade, prazo e permissões efetivas precisam
/// ser conferidos com o contexto externo antes de escolher uma rota.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Dispatch {
    pub kind: DispatchKind,
    pub data: Value,
    pub seq: u64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum GatewayError {
    InvalidFrame,
    UnexpectedFrame,
    ClockRegression,
    ClockOverflow,
    AckTimeout,
    Transport,
}

impl fmt::Display for GatewayError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self {
            Self::InvalidFrame => "frame inválido",
            Self::UnexpectedFrame => "frame incompatível com a fase da conexão",
            Self::ClockRegression => "o relógio do Gateway retrocedeu",
            Self::ClockOverflow => "prazo de heartbeat fora do intervalo",
            Self::AckTimeout => "heartbeat sem confirmação no prazo",
            Self::Transport => "transporte do Gateway indisponível",
        })
    }
}

impl std::error::Error for GatewayError {}

/// Limite de uma linha do laboratório, contando o LF final.
pub const MAX_LINE: usize = 64 * 1024;

/// Um objeto JSON por linha. O receptor deve limitar a própria leitura antes
/// de chamar esta função. A forma do objeto depende da operação solicitada.
pub fn decode_line(line: &[u8]) -> Result<Value, GatewayError> {
    if line.len() > MAX_LINE {
        return Err(GatewayError::InvalidFrame);
    }
    let body = line.strip_suffix(b"\n").ok_or(GatewayError::InvalidFrame)?;
    let body = body.strip_suffix(b"\r").unwrap_or(body);
    if body.contains(&b'\n') || body.contains(&b'\r') {
        return Err(GatewayError::InvalidFrame);
    }
    let mut parser = serde_json::Deserializer::from_slice(body);
    let value = parser
        .deserialize_map(Element)
        .map_err(|_| GatewayError::InvalidFrame)?;
    parser.end().map_err(|_| GatewayError::InvalidFrame)?;
    Ok(value)
}

// Aplicar a mesma validação em cada mapa, inclusive dentro de listas.
// A conversão direta para Value já teria apagado uma chave repetida.
#[derive(Clone, Copy)]
struct Element;

impl<'de> DeserializeSeed<'de> for Element {
    type Value = Value;

    fn deserialize<D: Deserializer<'de>>(self, input: D) -> Result<Value, D::Error> {
        input.deserialize_any(self)
    }
}

impl<'de> Visitor<'de> for Element {
    type Value = Value;

    fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("JSON com chaves únicas e números inteiros sem sinal")
    }

    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Value, A::Error> {
        let mut fields = Map::new();
        while let Some(key) = map.next_key::<String>()? {
            if fields.contains_key(&key) {
                return Err(A::Error::custom("chave duplicada"));
            }
            fields.insert(key, map.next_value_seed(self)?);
        }
        Ok(Value::Object(fields))
    }

    fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Value, A::Error> {
        let mut items = Vec::new();
        while let Some(item) = seq.next_element_seed(self)? {
            items.push(item);
        }
        Ok(Value::Array(items))
    }

    fn visit_str<E>(self, text: &str) -> Result<Value, E> {
        Ok(text.into())
    }

    fn visit_u64<E>(self, n: u64) -> Result<Value, E> {
        Ok(n.into())
    }

    fn visit_bool<E>(self, b: bool) -> Result<Value, E> {
        Ok(b.into())
    }

    fn visit_unit<E>(self) -> Result<Value, E> {
        Ok(Value::Null)
    }
}

/// O transporte deve devolver erro imediatamente se não puder aceitar a saída.
pub trait Transport {
    fn send(&mut self, frame: Value) -> Result<(), GatewayError>;
}

impl Transport for Vec<Value> {
    fn send(&mut self, frame: Value) -> Result<(), GatewayError> {
        self.push(frame);
        Ok(())
    }
}

impl<F: FnMut(Value) -> Result<(), GatewayError>> Transport for F {
    fn send(&mut self, frame: Value) -> Result<(), GatewayError> {
        self(frame)
    }
}

struct Connection {
    interval: u64,
    next_beat: u64,
    ack_deadline: Option<u64>,
    ready: bool,
}

struct Session {
    id: String,
    seq: u64,
}

pub struct Gateway<T: Transport> {
    transport: T,
    now: u64,
    connection: Option<Connection>,
    session: Option<Session>,
}

impl<T: Transport> Gateway<T> {
    pub fn new(transport: T) -> Self {
        Self {
            transport,
            now: 0,
            connection: None,
            session: None,
        }
    }

    pub fn transport(&self) -> &T {
        &self.transport
    }

    pub fn transport_mut(&mut self) -> &mut T {
        &mut self.transport
    }

    pub fn sequence(&self) -> Option<u64> {
        self.session.as_ref().map(|session| session.seq)
    }

    /// Durante a retomada, eventos perdidos podem chegar antes de RESUMED.
    pub fn is_ready(&self) -> bool {
        self.connection.as_ref().is_some_and(|c| c.ready)
    }

    /// Uma desconexão conserva a sessão para o próximo HELLO.
    pub fn disconnect(&mut self) {
        self.connection = None;
    }

    fn send(&mut self, frame: Value) -> Result<(), GatewayError> {
        self.transport
            .send(frame)
            .inspect_err(|_| self.disconnect())
    }

    fn advance(&mut self, now_ms: u64) -> Result<(), GatewayError> {
        if now_ms < self.now {
            return Err(GatewayError::ClockRegression);
        }
        self.now = now_ms;
        if self
            .connection
            .as_ref()
            .and_then(|c| c.ack_deadline)
            .is_some_and(|deadline| now_ms >= deadline)
        {
            self.disconnect();
            return Err(GatewayError::AckTimeout);
        }
        Ok(())
    }

    /// Chamar periodicamente mesmo que a fila de comandos esteja ocupada.
    pub fn tick(&mut self, now_ms: u64) -> Result<(), GatewayError> {
        self.advance(now_ms)?;
        if self
            .connection
            .as_ref()
            .is_some_and(|c| now_ms >= c.next_beat)
        {
            self.heartbeat()?;
        }
        Ok(())
    }

    fn heartbeat(&mut self) -> Result<(), GatewayError> {
        let c = self
            .connection
            .as_mut()
            .ok_or(GatewayError::UnexpectedFrame)?;
        let Some(next) = self.now.checked_add(c.interval) else {
            self.disconnect();
            return Err(GatewayError::ClockOverflow);
        };
        // Um pedido adicional do servidor não adia a batida periódica nem
        // prorroga o prazo de uma confirmação que já estamos aguardando.
        if self.now >= c.next_beat {
            c.next_beat = next;
        }
        c.ack_deadline.get_or_insert(next);
        self.send(json!({"op":1, "d":self.sequence()}))
    }

    /// Processa um frame por chamada. Somente os dois eventos de aplicação
    /// seguem para o consumidor. O protocolo de controle fica no Gateway.
    pub fn feed(
        &mut self,
        mut frame: Value,
        now_ms: u64,
    ) -> Result<Option<Dispatch>, GatewayError> {
        let op = frame["op"].as_u64().ok_or(GatewayError::InvalidFrame)?;
        // Uma invalidação explícita prevalece mesmo no limite do ACK.
        if op == 9 && frame["d"] == false && now_ms >= self.now && self.connection.is_some() {
            self.session = None;
        }
        self.advance(now_ms)?;
        match op {
            10 => self.hello(&frame["d"])?,
            _ if self.connection.is_none() => return Err(GatewayError::UnexpectedFrame),
            0 => {
                let data = frame["d"].take();
                let kind = frame["t"]
                    .as_str()
                    .filter(|s| !s.is_empty())
                    .ok_or(GatewayError::InvalidFrame)?;
                let seq = frame["s"].as_u64().ok_or(GatewayError::InvalidFrame)?;
                return self.dispatch(kind, seq, data);
            }
            1 => self.heartbeat()?,
            7 => self.disconnect(),
            9 if frame["d"].is_boolean() => self.disconnect(),
            11 if frame["d"].is_null() => {
                if let Some(c) = &mut self.connection {
                    c.ack_deadline = None;
                }
            }
            _ => return Err(GatewayError::InvalidFrame),
        }
        Ok(None)
    }

    fn hello(&mut self, data: &Value) -> Result<(), GatewayError> {
        if self.connection.is_some() {
            return Err(GatewayError::UnexpectedFrame);
        }
        let interval = data["heartbeat_interval"]
            .as_u64()
            .filter(|&ms| ms > 0 && data.as_object().is_some_and(|d| d.len() == 1))
            .ok_or(GatewayError::InvalidFrame)?;
        let next_beat = self
            .now
            .checked_add(interval)
            .ok_or(GatewayError::ClockOverflow)?;
        let frame = match &self.session {
            Some(session) => json!({"op":6, "d":{"session_id":session.id, "seq":session.seq}}),
            None => json!({"op":2, "d":{"client":"osaka-lab"}}),
        };
        self.send(frame)?;
        self.connection = Some(Connection {
            interval,
            next_beat,
            ack_deadline: None,
            ready: false,
        });
        Ok(())
    }

    fn dispatch(
        &mut self,
        name: &str,
        seq: u64,
        data: Value,
    ) -> Result<Option<Dispatch>, GatewayError> {
        let c = self
            .connection
            .as_mut()
            .ok_or(GatewayError::UnexpectedFrame)?;
        let fields = data.as_object().ok_or(GatewayError::InvalidFrame)?;
        if name == "READY" {
            if self.session.is_some() {
                return Err(GatewayError::UnexpectedFrame);
            }
            // Esta identidade só existe no simulador. Não há token nem URL.
            let id = data["session_id"]
                .as_str()
                .filter(|id| {
                    fields.len() == 1
                        && (5..=64).contains(&id.len())
                        && id.starts_with("lab-")
                        && id
                            .bytes()
                            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
                })
                .ok_or(GatewayError::InvalidFrame)?;
            self.session = Some(Session {
                id: id.to_owned(),
                seq,
            });
            c.ready = true;
            return Ok(None);
        }
        let session = self.session.as_mut().ok_or(GatewayError::UnexpectedFrame)?;
        if name == "RESUMED" {
            if c.ready || seq < session.seq {
                return Err(GatewayError::UnexpectedFrame);
            }
            session.seq = seq;
            c.ready = true;
            return Ok(None);
        }
        // Ordenar a conexão por sequência. Um mesmo ID em nova sequência
        // ainda precisa passar pela deduplicação e pelo detector de conflito.
        if seq <= session.seq {
            return Ok(None);
        }
        session.seq = seq;
        let kind = match name {
            "MESSAGE_CREATE" => DispatchKind::MessageCreate,
            "INTERACTION_CREATE" => DispatchKind::InteractionCreate,
            _ => return Ok(None),
        };
        Ok(Some(Dispatch { kind, data, seq }))
    }
}
