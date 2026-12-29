//! O adaptador nativo consulta a fonte diretamente sob o acesso exclusivo
//! do ensaio. A entrada NDJSON não pode declarar que uma imagem é confiável.
use crate::Replay;
use osaka_store::{Error, GuildDocument, GuildId, ReceiptKey};
use serde_json::Value;

impl Replay {
    /// Consulte aqui o banco atual. O marcador da consulta deve existir
    /// antes da leitura de prefixo, canal e sessão, mesmo se a busca falhar.
    pub fn refresh_from(
        &mut self,
        id: GuildId,
        fetch: impl FnOnce(GuildId) -> Result<Vec<Value>, Error>,
    ) -> Result<(), Error> {
        let result = self
            .consumer
            .read_bot_records(id, fetch)
            .and_then(|reply| self.consumer.finish_bot_read(reply));
        self.retain_live_handles(id);
        result
    }

    /// A função injetada pelo adaptador deve fazer uma consulta completa e
    /// nova. Só o adaptador conhece a origem e a atualidade desses registros.
    pub fn reconfirm_from(
        &mut self,
        id: GuildId,
        fetch: impl FnOnce(GuildId) -> Result<Vec<Value>, Error>,
    ) -> Result<Vec<ReceiptKey>, Error> {
        let result = match fetch(id) {
            Ok(records) => match GuildDocument::from_records(records.iter().cloned()) {
                Ok(image) => self.consumer.reconfirm_voice(id, |_| Ok(image)),
                Err(error) => {
                    // Mesmo um lote que falhou com NotGuild pode conter
                    // o único indício de corte. Preservar o erro da fonte.
                    let _ = self.consumer.observe_records(id, records);
                    Err(error)
                }
            },
            // Uma falha de conversão sem o lote bruto também precisa
            // passar pela política de suspensão do consumidor.
            Err(error) => self.consumer.reconfirm_voice(id, |_| Err(error)),
        };
        self.retain_live_handles(id);
        result
    }
}
