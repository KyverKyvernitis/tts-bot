//! No máximo uma busca por operação, sob acesso exclusivo ao consumidor.
use crate::Source;
use osaka_store::{Error, GuildDocument, GuildId, ReceiptKey};
use osaka_voice::VoiceConsumer;
use serde_json::{json, Value};

/// Encaminha o lote inteiro ao leitor do painel, inclusive registros inválidos.
pub fn observe<S: Source + ?Sized>(
    consumer: &mut VoiceConsumer,
    id: GuildId,
    source: &mut S,
) -> Result<Vec<ReceiptKey>, Error> {
    match source.fetch(id) {
        Ok(records) => consumer.observe_records(id, records),
        // Sem lote bruto, só o consumidor decide se a falha de conversão
        // exige nova confirmação. O caminho de erro nunca fornece uma imagem.
        Err(error) => consumer.reconfirm_voice(id, |_| Err(error)),
    }
}

/// O marcador da consulta deve existir antes da busca de prefixo e sessão.
pub fn refresh<S: Source + ?Sized>(
    consumer: &mut VoiceConsumer,
    id: GuildId,
    source: &mut S,
) -> Result<(), Error> {
    let reply = consumer.read_bot_records(id, |guild| source.fetch(guild))?;
    consumer.finish_bot_read(reply)
}

/// Exige uma consulta nova e integral à fonte atual. Nunca use o cache
/// ou o histórico do replay como fonte para esta operação.
pub fn reconfirm<S: Source + ?Sized>(
    consumer: &mut VoiceConsumer,
    id: GuildId,
    source: &mut S,
) -> Result<Vec<ReceiptKey>, Error> {
    let records = match source.fetch(id) {
        Ok(records) => records,
        Err(error) => return consumer.reconfirm_voice(id, |_| Err(error)),
    };
    match GuildDocument::from_records(records.iter().cloned()) {
        Ok(image) => consumer.reconfirm_voice(id, |_| Ok(image)),
        Err(error) => {
            // Um perfil pode ter interrompido a conversão antes do único
            // indício de corte. Preserve esse indício e devolva o erro original.
            let _ = consumer.observe_records(id, records);
            Err(error)
        }
    }
}

/// O protocolo de replay não permite que o próprio JSON confirme a fonte.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ReplayOp {
    Observe,
    Refresh,
}

/// Produz um evento de `bot --replay` com o lote da mesma busca, sem mesclar
/// registros, preencher campos ausentes ou converter os IDs internos.
pub fn replay_event(id: GuildId, op: ReplayOp, records: Vec<Value>) -> Value {
    let op = match op {
        ReplayOp::Observe => "observe",
        ReplayOp::Refresh => "refresh",
    };
    let mut event = json!({"guild_id": id.to_string(), "op": op});
    event["records"] = Value::Array(records);
    event
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn replay_preserves_order_ids_and_missing_fields_even_in_a_rejected_batch() {
        let long = 9_007_199_254_740_993_i64;
        let id = serde_json::from_value(json!(long)).unwrap();
        let records = vec![
            json!({"guild_id":long, "type":"user", "user_id":1}),
            json!({"guild_id":long.to_string(), "dashboard_revision":null, "tts_enabled":false}),
            json!({"guild_id":long, "type":"guild", "tts_last_disabled_revision":0}),
        ];
        for (op, name) in [
            (ReplayOp::Observe, "observe"),
            (ReplayOp::Refresh, "refresh"),
        ] {
            let line = serde_json::to_vec(&replay_event(id, op, records.clone())).unwrap();
            assert_eq!(
                serde_json::from_slice::<Value>(&line).unwrap(),
                json!({"op":name, "guild_id":"9007199254740993", "records":records})
            );
        }
    }
}
