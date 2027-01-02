//! Estado do dono do Gateway. O gravador é o único que espera por disco.
use super::{Dispatch, DispatchKind, GuildId, Plan, Result};
use crate::journal::{checksum, Journal, Record, State, SEED};
use bot::receipts::{Reject, Window};
use std::{
    collections::VecDeque,
    io,
    path::Path,
    sync::mpsc::{Receiver, TryRecvError},
    time::{SystemTime, UNIX_EPOCH},
};

// Uma vaga cobre admissão, trabalho (inclusive na cog) e ACK de conclusão.
// Menor que a fila de 256 do diário. Reservar espaço para registrar também
// as recusas de domínio quando os 64 trabalhos do pool estão ocupados.
const IN_FLIGHT: usize = 128;
type Ack = Receiver<io::Result<()>>;

struct Waiting {
    event: u64,
    ack: Ack,
    plan: Result<Plan>,
}

pub(super) struct Durable {
    journal: Journal,
    window: Window<Record>,
    anchor: u64,
    start: u64,
    waiting: VecDeque<Waiting>,
    closing: VecDeque<Ack>,
    failed: bool,
}

// O ID barra a repetição. O resumo só distingue duplicate de conflict.
// No formato OSAKAW01 a ordem dos campos, seq e relógio não alteram o resumo.
fn signature(bot: GuildId, dispatch: &mut Dispatch) -> u64 {
    dispatch.data.sort_all_objects();
    let kind = u8::from(dispatch.kind == DispatchKind::MessageCreate);
    let seed = checksum(checksum(SEED, &bot.get().to_le_bytes()), &[kind]);
    checksum(
        seed,
        &serde_json::to_vec(&dispatch.data).expect("JSON do Gateway"),
    )
}

fn confirmed(ack: &Ack) -> Option<bool> {
    match ack.try_recv() {
        Ok(Ok(())) => Some(true),
        Err(TryRecvError::Empty) => None,
        _ => Some(false),
    }
}

impl Durable {
    pub(super) fn open(dir: &Path, start: u64) -> io::Result<Self> {
        let wall = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_err(io::Error::other)?
            .as_millis() as u64;
        let (journal, records) = Journal::open(dir)?;
        let window = Window::restore(
            journal.floor(),
            records.into_iter().map(|r| (r.event, r, Some(r.at_ms))),
        )
        .map_err(|_| io::ErrorKind::InvalidData)?;
        Ok(Self {
            anchor: wall.max(journal.latest_ms()),
            start,
            journal,
            window,
            waiting: VecDeque::new(),
            closing: VecDeque::new(),
            failed: false,
        })
    }

    fn time(&self, now: u64) -> u64 {
        self.anchor.saturating_add(now.saturating_sub(self.start))
    }

    pub(super) fn pending(&self) -> usize {
        self.waiting.len() + self.closing.len()
    }

    pub(super) fn scheduled(&self) -> impl Iterator<Item = GuildId> + '_ {
        self.waiting
            .iter()
            .filter_map(|w| w.plan.as_ref().ok().map(|p| p.permit.access.guild_id))
    }

    fn append(&mut self, record: Record) -> Result<Ack> {
        self.healthy()?;
        self.journal.try_append(record).map_err(|_| {
            // Uma falha depois da reserva pode separar a imagem e o WAL.
            // Não avançar a janela de novo até reabrir o diário íntegro.
            self.failed = true;
            "receipt_failure"
        })
    }

    pub(super) fn healthy(&self) -> Result<()> {
        if self.failed {
            Err("receipt_failure")
        } else {
            Ok(())
        }
    }

    pub(super) fn admit(
        &mut self,
        bot: GuildId,
        event: u64,
        mut dispatch: Dispatch,
        now: u64,
        active: usize,
        plan: impl FnOnce(Dispatch) -> Result<Plan>,
    ) -> Result<()> {
        self.healthy()?;
        let signature = signature(bot, &mut dispatch);
        let at_ms = self.time(now);
        let record = Record {
            event,
            signature,
            at_ms,
            state: State::Pending,
        };
        let full = self.pending() + active >= IN_FLIGHT;
        let result = if full {
            self.window.check(event, at_ms)
        } else {
            self.window.admit(event, record, at_ms)
        };
        match result {
            Err(Reject::Retained) => {
                let first = self.window.get(event).expect("recibo retido");
                return Err(if first.signature != signature {
                    "conflict"
                } else if first.state == State::Uncertain {
                    "uncertain"
                } else {
                    "duplicate"
                });
            }
            Err(Reject::Stale) => return Err("stale"),
            Err(Reject::Full) => return Err("receipt_busy"),
            Ok(()) if full => return Err("receipt_busy"),
            Ok(()) => (),
        }
        let ack = self.append(record)?;
        self.waiting.push_back(Waiting {
            event,
            ack,
            plan: plan(dispatch),
        });
        Ok(())
    }

    pub(super) fn next(&mut self) -> Option<(u64, Result<Plan>)> {
        while let Some(ok) = self.closing.front().and_then(confirmed) {
            self.closing.pop_front();
            self.failed |= !ok;
        }
        let ok = confirmed(&self.waiting.front()?.ack)?;
        self.failed |= !ok;
        let item = self.waiting.pop_front()?;
        Some((item.event, self.healthy().and(item.plan)))
    }

    pub(super) fn complete(&mut self, event: u64, now: u64) -> Result<()> {
        let at_ms = self.time(now);
        let mut record = *self.window.get(event).expect("evento em voo");
        record.state = State::Done;
        record.at_ms = at_ms;
        let ack = self.append(record)?;
        self.closing.push_back(ack);
        // O diário confirma em ordem. Toda ação posterior exige o ACK de
        // sua admissão, incluindo as operações que vieram antes dela.
        assert!(self.window.complete(event, at_ms));
        *self.window.get_mut(event).unwrap() = record;
        Ok(())
    }

    pub(super) fn close(self) -> io::Result<()> {
        self.journal.close()?;
        if self.failed {
            Err(io::Error::other("falha nos recibos"))
        } else {
            Ok(())
        }
    }
}
