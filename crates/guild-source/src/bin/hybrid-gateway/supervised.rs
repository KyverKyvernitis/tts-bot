//! Acesso ao auxiliar compartilhado. O Gateway mantém os prazos,
//! autorizações e recibos. O supervisor pode trocar o filho entre pedidos.
use super::{emit, GuildId, Hybrid, LabSource, Output, Result};
use bot::runtime::CogHost;
use serde_json::{json, Value};
use std::{
    io,
    path::PathBuf,
    sync::mpsc::{self, Receiver, TryRecvError},
    time::{Duration, Instant},
};

pub(super) struct Config {
    pub pair: bool,
    pub root: PathBuf,
    pub python: PathBuf,
    pub initial: String,
}

pub(super) struct Cogs {
    host: CogHost,
    replies: Receiver<(u64, Value)>,
    clicks: Vec<(u64, GuildId, Instant)>,
    control_pending: bool,
}

impl Cogs {
    pub fn start(config: Config) -> Result<Self> {
        // No máximo 16 cliques e uma operação de controle em trânsito.
        let (tx, replies) = mpsc::sync_channel(32);
        let host = CogHost::start(
            config.pair,
            config.root,
            config.python,
            &config.initial,
            move |id, reply| {
                tx.try_send((id, reply))
                    .map_err(|_| io::ErrorKind::BrokenPipe.into())
            },
        )
        .map_err(|_| "invalid_supervisor")?;
        Ok(Self {
            host,
            replies,
            clicks: Vec::new(),
            control_pending: false,
        })
    }

    pub fn pending(&self) -> bool {
        self.control_pending || !self.clicks.is_empty()
    }

    pub fn control(&mut self, mut command: Value) -> Result<()> {
        if self.control_pending {
            return Err("control_busy");
        }
        // Zero é reservado ao operador e nunca é um ID do Discord.
        let request = if command == "status" {
            None
        } else if command.as_object().is_some_and(|m| m.len() == 1) && command["update"].is_object()
        {
            Some(command["update"].take())
        } else {
            return Err("invalid_control");
        };
        self.host.control(0, request)?;
        self.control_pending = true;
        Ok(())
    }

    pub fn forward(
        &mut self,
        router: &mut Hybrid<LabSource>,
        out: &Output,
        mut row: Value,
    ) -> Result<()> {
        let start = Instant::now();
        let event: GuildId =
            serde_json::from_value(row["event_id"].take()).map_err(|_| "invalid_id")?;
        let mut request = row["request"].take();
        let (serial, left) = match router.take_delivery(event) {
            Ok(ticket) => ticket,
            Err(code) => {
                if code != "duplicate" {
                    router.abandon_feedback(event);
                }
                return emit(out, json!({"event_id":event,"error":code}));
            }
        };
        request["remaining_ms"] = json!(left);
        let result = if self.clicks.len() >= 16 {
            Err("helper_busy")
        } else {
            self.host
                .submit_admitted(serial, event.get(), request, start)
        };
        if let Err(code) = result {
            router.abandon_feedback(event);
            return emit(out, json!({"event_id":event,"error":code}));
        }
        self.clicks
            .push((serial, event, start + Duration::from_millis(left)));
        Ok(())
    }

    pub fn poll(&mut self, router: &mut Hybrid<LabSource>, out: &Output) -> Result<()> {
        // Mesmo com a fila parada durante uma troca, o dono do Gateway
        // termina um pedido vencido sem esperar o retorno do Python.
        let now = Instant::now();
        let mut i = 0;
        while i < self.clicks.len() {
            if self.clicks[i].2 > now {
                i += 1;
                continue;
            }
            let (_, event, _) = self.clicks.swap_remove(i);
            router.abandon_feedback(event);
            emit(out, json!({"event_id":event,"error":"expired"}))?;
        }
        loop {
            let (id, mut reply) = match self.replies.try_recv() {
                Ok(item) => item,
                Err(TryRecvError::Empty) => return Ok(()),
                Err(TryRecvError::Disconnected) => return Err("supervisor_exit"),
            };
            if id == 0 {
                self.control_pending = false;
                reply["core_pid"] = json!(std::process::id());
                emit(out, json!({"supervisor":reply}))?;
                continue;
            }
            let Some(index) = self.clicks.iter().position(|(serial, _, _)| *serial == id) else {
                continue; // O prazo já encerrou a chamada.
            };
            let (_, event, _) = self.clicks.swap_remove(index);
            let answer = if reply["ok"] == true {
                let mut line = serde_json::to_vec(&reply["result"]).map_err(|_| "invalid_reply")?;
                line.push(b'\n');
                router
                    .finish_feedback(event, &line)
                    .unwrap_or_else(|code| json!({"event_id":event,"error":code}))
            } else {
                router.abandon_feedback(event);
                json!({"event_id":event,"error":reply["error"]})
            };
            emit(out, answer)?;
        }
    }

    pub fn shutdown(self) -> Result<()> {
        self.host.shutdown().map_err(|_| "supervisor_exit")
    }
}
