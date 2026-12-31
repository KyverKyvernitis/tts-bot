//! Fonte síncrona somente para o laboratório descartável do painel.
use crate::Source;
use mongodb::{
    bson::{doc, Bson, Document},
    error::ErrorKind,
    options::{ClientOptions, ReadConcern},
    sync::{Client, Collection},
};
use osaka_store::{Error, GuildId};
use serde_json::{json, Value};
use std::{net::SocketAddr, num::NonZeroU16, time::Duration};

const TIMEOUT: Duration = Duration::from_secs(5);

/// A única entrada de conexão é a porta do mongod local criado por mongoLab.
#[derive(Clone)]
pub struct MongoSource {
    settings: Collection<Document>,
}

fn options(port: NonZeroU16) -> ClientOptions {
    let address = SocketAddr::from(([127, 0, 0, 1], port.get()));
    ClientOptions::builder()
        .hosts(vec![address.into()])
        .direct_connection(true)
        .connect_timeout(TIMEOUT)
        .server_selection_timeout(TIMEOUT)
        .read_concern(ReadConcern::majority())
        .retry_reads(false)
        .retry_writes(false)
        .build()
}

impl MongoSource {
    pub fn loopback(port: NonZeroU16) -> Result<Self, Error> {
        let client = Client::with_options(options(port)).map_err(|_| Error::Unavailable)?;
        Ok(Self {
            settings: client.database("lab").collection("settings"),
        })
    }
}

// Mesmo recorte de guilda de dashboardConfigRepository.load(..., guildOnly).
// null inclui o campo ausente. O Store valida o lote após a consulta, pois
// o Mongo também pode casar com um elemento de array em campos malformados.
fn filter(id: GuildId) -> Result<Document, Error> {
    Ok(doc! {
        "guild_id": id.to_bson_long()?,
        "user_id": Bson::Null,
        "type": { "$in": ["guild", Bson::Null, ""] }
    })
}

// Preserve os tipos até a fronteira JSON. Snowflakes Long usam decimal para
// o painel poder encaminhar os eventos sem perder precisão em JavaScript.
// Revisões Long continuam inteiros para o Store. Não preencher valores ausentes.
fn value(key: &str, raw: Bson) -> Result<Value, Error> {
    // A sessão é um identificador textual atribuído pelo bot. Converter um
    // número em string aqui encobriria um tipo inválido no refresh.
    let snowflake =
        key != "tts_voice_session_id" && (key.ends_with("_id") || key.ends_with("_ids"));
    match raw {
        Bson::Int64(n) if snowflake => Ok(n.to_string().into()),
        Bson::Int32(n) if key == "guild_id" => Ok(n.to_string().into()),
        // Os nomes das seções não são nomes de campos de configuração.
        Bson::Document(doc) if key == "dashboard_section_revisions" => {
            let mut stamps = serde_json::Map::new();
            for (section, stamp) in doc {
                stamps.insert(section, value("", stamp)?);
            }
            Ok(Value::Object(stamps))
        }
        Bson::Document(doc) => record(doc),
        Bson::Array(items) => items
            .into_iter()
            .map(|item| value(key, item))
            .collect::<Result<_, _>>()
            .map(Value::Array),
        // NaN e infinito não podem se tornar null e parecer uma ausência válida.
        Bson::Double(n) if !n.is_finite() => Ok(json!({"$numberDouble": n.to_string()})),
        other => serde_json::to_value(other).map_err(|_| Error::InvalidDocument),
    }
}

fn record(doc: Document) -> Result<Value, Error> {
    let mut fields = serde_json::Map::new();
    for (key, raw) in doc {
        let entry = value(&key, raw)?;
        fields.insert(key, entry);
    }
    Ok(Value::Object(fields))
}

fn read_error(error: mongodb::error::Error) -> Error {
    match *error.kind {
        ErrorKind::Bson(_) | ErrorKind::BsonDeserialization(_) => Error::InvalidDocument,
        _ => Error::Unavailable,
    }
}

impl Source for MongoSource {
    fn fetch(&mut self, id: GuildId) -> Result<Vec<Value>, Error> {
        let cursor = self
            .settings
            .find(filter(id)?)
            .projection(doc! { "_id": 0 })
            .max_time(TIMEOUT)
            .run()
            .map_err(read_error)?;
        // Nunca devolver parte do cursor como imagem íntegra. As falhas do
        // domínio (tipo, revisão, duplicidade) só são avaliadas pelo Store.
        cursor
            .map(|item| record(item.map_err(read_error)?))
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use osaka_store::GuildDocument;

    #[test]
    fn lab_is_direct_and_never_accepts_a_seed_list_or_credentials() {
        let opts = options(27019.try_into().unwrap());
        assert_eq!(opts.hosts.len(), 1);
        assert_eq!(opts.hosts[0].to_string(), "127.0.0.1:27019");
        assert_eq!(opts.direct_connection, Some(true));
        assert_eq!(opts.retry_reads, Some(false));
        assert_eq!(opts.retry_writes, Some(false));
        assert!(opts.credential.is_none());
    }

    #[test]
    fn filter_uses_signed_bson_long_even_for_a_small_guild() {
        for n in [1, 9_007_199_254_740_993_i64, i64::MAX] {
            let query = filter(n.to_string().parse().unwrap()).unwrap();
            assert_eq!(query.get_i64("guild_id").unwrap(), n);
        }
        let overflow = "9223372036854775808".parse().unwrap();
        assert_eq!(filter(overflow), Err(Error::InvalidGuildId));
    }

    #[test]
    fn long_ids_and_revision_stamps_round_trip_without_floats() {
        let n = 123_456_789_012_345_678_i64;
        let rev = 2_147_483_648_i64;
        let raw = doc! {
            "guild_id": n, "dashboard_revision": rev,
            "dashboard_section_revisions": {"tts":rev, "role_id":rev},
            "tts_enabled": true, "tts_voice_channel_id": n+1,
            "nested": {"role_ids":[n, n+1]}, "user_id": Bson::Null,
        };
        let row = record(raw).unwrap();
        assert_eq!(row["guild_id"], n.to_string());
        assert_eq!(row["dashboard_section_revisions"]["role_id"], rev);
        assert_eq!(row["tts_voice_channel_id"], (n + 1).to_string());
        assert_eq!(
            row["nested"]["role_ids"],
            json!([n.to_string(), (n + 1).to_string()])
        );
        assert_eq!(row.get("user_id"), Some(&Value::Null));
        assert!(row.get("type").is_none());
        assert!(row.get("tts_last_disabled_revision").is_none());
        for cut in [0_i64, rev - 1] {
            let mut full = row.clone();
            full["tts_last_disabled_revision"] =
                value("tts_last_disabled_revision", cut.into()).unwrap();
            let doc = GuildDocument::from_records([full]).unwrap();
            assert_eq!(doc.tts_revision(), rev as u64);
            assert_eq!(json!(doc)["tts_last_disabled_revision"], cut);
        }
    }

    #[test]
    fn a_numeric_session_must_not_become_valid_text_during_refresh() {
        use osaka_store::Store;
        let initial = doc! {
            "guild_id": 411_i64, "tts_voice_channel_id": 422_i64,
            "tts_voice_session_id": "original", "bot_prefix": "!"
        };
        let original = GuildDocument::from_records([record(initial.clone()).unwrap()]).unwrap();
        let mut store = Store::default();
        let id = original.guild_id;
        store.observe(original.clone()).unwrap();
        let request = store.begin_bot_read(id).unwrap();
        let mut invalid = initial;
        invalid.insert("tts_voice_session_id", 5_i64);
        invalid.insert("bot_prefix", "?");
        let reply = GuildDocument::from_records([record(invalid).unwrap()]).unwrap();
        assert_eq!(
            store.finish_bot_read(request, reply),
            Err(Error::InvalidDocument)
        );
        assert_eq!(store.get(id), Some(&original));
    }

    #[test]
    fn malformed_values_are_preserved_until_the_consumer_decides() {
        for rev in [
            Bson::Null,
            "8".into(),
            Bson::Double(8.0),
            Bson::Double(f64::NAN),
            Bson::Array(vec![8.into()]),
        ] {
            let row = record(doc! {
                "guild_id": 1_i64, "dashboard_revision": rev.clone(),
                "tts_enabled":false, "tts_last_disabled_revision":8_i64
            })
            .unwrap();
            assert_eq!(row["tts_last_disabled_revision"], 8);
            assert_eq!(row["dashboard_revision"].is_null(), rev == Bson::Null);
            assert!(GuildDocument::from_records([row]).is_err());
        }
    }
}
