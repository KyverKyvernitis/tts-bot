//! Consumidor de voz em memória. O mesmo dono ordena observações, efeitos e
//! primeiros quadros. Nenhum chamador fornece um snapshot para autorizar a fila.
#![forbid(unsafe_code)]

mod cancellation;
pub mod pcm;
mod reader;
pub mod session;

pub use cancellation::{CancelError, ClearReceipt, Playback, Terminal};
pub use osaka_tts::{Play, Session};

use osaka_store::{BotRead, Error, GuildDocument, GuildId, ReceiptKey, Store};
use osaka_tts::queue::{Admission, GuildQueue, Snapshot};
use serde_json::Value;
use std::{collections::BTreeMap, sync::Arc};
use tts_policy::pending::Entry;

pub struct VoiceConsumer {
    store: Store,
    capacity: usize,
    active: BTreeMap<u64, ActiveQueue>,
    // Reentregas do ensaio ainda podem chegar depois de release_idle.
    history: BTreeMap<u64, cancellation::History>,
}

struct ActiveQueue {
    queue: GuildQueue,
    instance: Arc<()>,
    last_playback: Option<Playback>,
    reserved_pcm: Option<Arc<pcm::Stream>>,
    playing_pcm: Option<Arc<pcm::Stream>>,
}

/// Um token só identifica uma fala dentro da instância que o reservou.
#[derive(Debug)]
pub struct Reservation {
    guild: GuildId,
    token: u64,
    instance: Arc<()>,
}

impl Reservation {
    pub fn token(&self) -> u64 {
        self.token
    }

    fn belongs_to(&self, slot: &ActiveQueue) -> bool {
        Arc::ptr_eq(&slot.instance, &self.instance)
    }
}

/// Resposta inseparável da consulta original, consumida uma única vez.
#[derive(Debug)]
#[must_use = "entregue a resposta a finish_bot_read ou descarte a consulta"]
pub struct BotReply {
    guild: GuildId,
    read: BotRead,
    document: GuildDocument,
}

fn snapshot(doc: &GuildDocument) -> Snapshot {
    Snapshot {
        revision: doc.dashboard_revision,
        tts_revision: doc.tts_revision(),
        enabled: doc.tts_enabled,
        last_disabled: doc.tts_last_disabled_revision,
    }
}

impl VoiceConsumer {
    pub fn new(capacity: usize) -> Result<Self, Error> {
        Self::from_store(capacity, Store::default())
    }

    /// Restaura os recibos e as suspensões. A fila é volátil. Para uma cópia
    /// regravada por outra versão use antes Store::from_rewritten_snapshot.
    pub fn from_store(capacity: usize, store: Store) -> Result<Self, Error> {
        if capacity == 0 {
            return Err(Error::InvalidUpdate);
        }
        Ok(Self {
            store,
            capacity,
            active: BTreeMap::new(),
            history: BTreeMap::new(),
        })
    }

    /// Acesso somente para inspeção, consulta de pendências e serialização.
    pub fn store(&self) -> &Store {
        &self.store
    }

    pub fn queue(&self, id: GuildId) -> Option<&GuildQueue> {
        self.active.get(&id.get()).map(|slot| &slot.queue)
    }

    pub fn observe_records(
        &mut self,
        id: GuildId,
        records: impl IntoIterator<Item = Value>,
    ) -> Result<Vec<ReceiptKey>, Error> {
        let result = self.store.observe_records(id, records);
        self.after_observation(id, result)
    }

    /// A fonte pode ter falhado ao converter a imagem antes de entregá-la.
    /// Nesse caso não há como distinguir uma leitura antiga de um novo corte.
    fn fetch<T>(
        &mut self,
        id: GuildId,
        fetch: impl FnOnce(GuildId) -> Result<T, Error>,
    ) -> Result<T, Error> {
        fetch(id).inspect_err(|error| {
            if matches!(
                error,
                Error::InvalidDocument | Error::InvalidRevision | Error::InvalidGuildId
            ) {
                self.store.require_voice_confirmation(id);
                self.invalidate(id);
            }
        })
    }

    /// Consulte a fonte atual na chamada. Não reutilize a imagem do cache.
    pub fn reconfirm_voice(
        &mut self,
        id: GuildId,
        fetch: impl FnOnce(GuildId) -> Result<GuildDocument, Error>,
    ) -> Result<Vec<ReceiptKey>, Error> {
        let document = self.fetch(id, fetch)?;
        let result = self.store.reconfirm_voice(id, document);
        self.after_observation(id, result)
    }

    /// A consulta começa antes da busca, inclusive após perder uma resposta
    /// de escrita. Uma busca que falha também supera a anterior.
    pub fn read_bot(
        &mut self,
        id: GuildId,
        fetch: impl FnOnce(GuildId) -> Result<GuildDocument, Error>,
    ) -> Result<BotReply, Error> {
        let read = self.store.begin_bot_read(id)?;
        let document = self.fetch(id, fetch)?;
        Ok(BotReply {
            guild: id,
            read,
            document,
        })
    }

    /// Prefira este caminho se a fonte oferece registros brutos. Mesmo uma
    /// leitura que falha na conversão pode trazer evidência de um corte.
    pub fn read_bot_records(
        &mut self,
        id: GuildId,
        fetch: impl FnOnce(GuildId) -> Result<Vec<Value>, Error>,
    ) -> Result<BotReply, Error> {
        let read = self.store.begin_bot_read(id)?;
        let records = self.fetch(id, fetch)?;
        // A identidade pode estar legível mesmo se a revisão for inválida.
        // Só ignore um lote inteiro quando nenhum item puder ser da guilda.
        if !records.is_empty()
            && records.iter().all(|record| {
                !record["user_id"].is_null()
                    || record["type"] == "user"
                    || serde_json::from_value::<GuildId>(record["guild_id"].clone())
                        .is_ok_and(|other| other != id)
            })
        {
            return Err(Error::NotGuild);
        }
        let document = match GuildDocument::from_records(records.iter().cloned()) {
            Ok(document) => document,
            Err(error) => {
                // Ainda sob a mesma consulta. O Store avalia o lote inteiro,
                // inclusive campos legíveis de um documento incompleto.
                self.observe_records(id, records)?;
                return Err(error);
            }
        };
        Ok(BotReply {
            guild: id,
            read,
            document,
        })
    }

    /// Tanto uma resposta superada quanto uma revisão nova podem devolver
    /// Conflict. Não reaproveite a resposta. Consulte o painel separadamente.
    /// Uma atualização da sessão nunca substitui a confirmação da voz.
    pub fn finish_bot_read(&mut self, reply: BotReply) -> Result<(), Error> {
        let result = self.store.finish_bot_read(reply.read, reply.document);
        if self.store.voice(reply.guild).is_err() {
            self.invalidate(reply.guild);
        }
        result
    }

    fn invalidate(&mut self, id: GuildId) {
        if let Some(slot) = self.active.get_mut(&id.get()) {
            // A 12 conflitante pode ter chegado depois do aniversário 13.
            // Invalidar abaixo da revisão já aplicada não teria efeito.
            let revision = slot.queue.snapshot().map_or(0, |s| s.revision);
            slot.queue.invalidate(revision);
        }
    }

    fn after_observation(
        &mut self,
        id: GuildId,
        result: Result<Vec<ReceiptKey>, Error>,
    ) -> Result<Vec<ReceiptKey>, Error> {
        let current = match self.store.voice(id) {
            Ok(doc) => snapshot(doc),
            Err(error) => {
                self.invalidate(id);
                return Err(result.err().unwrap_or(error));
            }
        };
        let keys = result?;
        self.resume_tts(id)?;
        // Uma reconfirmação pode não criar nenhuma chave. A fila ainda
        // precisa de observação explícita para sair da suspensão.
        if let Some(slot) = self.active.get_mut(&id.get()) {
            if slot.queue.suspended() || slot.queue.snapshot() != Some(current) {
                slot.queue
                    .observe(current)
                    .map_err(|_| Error::InvalidRevision)?;
                slot.stop_revoked();
            }
        }
        Ok(keys)
    }

    fn resume_tts(&mut self, id: GuildId) -> Result<(), Error> {
        for key in self.store.pending(id) {
            if key.section == "tts" {
                self.deliver(&key)?;
            }
        }
        Ok(())
    }

    /// Na reentrega o Store devolve a contagem original sem chamar a fila.
    pub fn deliver(&mut self, key: &ReceiptKey) -> Result<usize, Error> {
        if key.section != "tts" {
            return Err(Error::InvalidUpdate);
        }
        let slot = self.active.get_mut(&key.guild_id.get());
        self.store.try_apply(key, |doc| {
            let Some(slot) = slot else { return Ok(0) };
            let receipt = slot
                .queue
                .observe(snapshot(doc))
                .map_err(|_| Error::InvalidRevision)?;
            slot.stop_revoked();
            Ok(receipt.discarded.len())
        })
    }

    /// Confirme somente após receber o resultado da entrega.
    pub fn confirm(&mut self, key: &ReceiptKey) -> Result<(), Error> {
        if key.section != "tts" {
            return Err(Error::InvalidUpdate);
        }
        self.store.confirm(key)
    }

    pub fn admit(&mut self, id: GuildId, entries: Vec<Entry>) -> Result<Admission, Error> {
        let state = snapshot(self.store.voice(id)?);
        if let Some(slot) = self.active.get_mut(&id.get()) {
            slot.reap_abandoned();
            let report = slot
                .queue
                .admit(state, entries)
                .map_err(|_| Error::InvalidUpdate)?;
            slot.stop_revoked();
            return Ok(report);
        }

        // Após reinício, resolver a entrega anterior antes de criar a fila.
        self.resume_tts(id)?;
        let mut queue = GuildQueue::new(self.capacity).map_err(|_| Error::InvalidUpdate)?;
        let report = queue
            .admit(state, entries)
            .map_err(|_| Error::InvalidUpdate)?;
        if report.accepted {
            self.active.insert(
                id.get(),
                ActiveQueue {
                    queue,
                    instance: Arc::new(()),
                    last_playback: None,
                    reserved_pcm: None,
                    playing_pcm: None,
                },
            );
        }
        Ok(report)
    }

    pub fn reserve(&mut self, id: GuildId) -> Option<Reservation> {
        self.store.voice(id).ok()?;
        let slot = self.active.get_mut(&id.get())?;
        slot.reap_abandoned();
        Some(Reservation {
            guild: id,
            token: slot.queue.reserve()?,
            instance: Arc::clone(&slot.instance),
        })
    }

    fn owner(&mut self, r: &Reservation) -> Option<&mut GuildQueue> {
        self.active
            .get_mut(&r.guild.get())
            .filter(|slot| r.belongs_to(slot))
            .map(|slot| &mut slot.queue)
    }

    pub fn prepared(&mut self, r: &Reservation) -> bool {
        self.owner(r).is_some_and(|q| q.prepared(r.token))
    }

    pub fn abort(&mut self, r: &Reservation) -> bool {
        let aborted = self.owner(r).is_some_and(|q| q.abort_reservation(r.token));
        if aborted {
            self.active.get_mut(&r.guild.get()).unwrap().stop_revoked();
        }
        aborted
    }

    /// Chamar no primeiro quadro, sob a mesma ordem exclusiva das leituras.
    /// Para ensaios antigos, a identidade local é gerada no início da fala.
    pub fn try_start(&mut self, r: &Reservation) -> Result<bool, Error> {
        self.start(r, None, None)
    }

    pub fn finish(&mut self, r: &Reservation) -> bool {
        self.active.get_mut(&r.guild.get()).is_some_and(|slot| {
            r.belongs_to(slot) && slot.playing_pcm.is_none() && slot.queue.finish(r.token)
        })
    }

    /// Encerra a fila ociosa. O Store conserva suspensões e recibos. Guarde
    /// o detalhe dos descartes antes de confirmar a entrega de TTS.
    pub fn release_idle(&mut self, id: GuildId) -> bool {
        let Some(slot) = self.active.get_mut(&id.get()) else {
            return false;
        };
        slot.reap_abandoned();
        let q = &slot.queue;
        if q.suspended()
            || q.current().is_some()
            || q.reserved().is_some()
            || !q.pending().is_empty()
            || self
                .store
                .pending(id)
                .iter()
                .any(|key| key.section == "tts")
        {
            return false;
        }
        self.active.remove(&id.get());
        true
    }
}
