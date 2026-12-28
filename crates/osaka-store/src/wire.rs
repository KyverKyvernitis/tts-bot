//! A ausência da marca é informação. Mantê-la até na restauração evita
//! transformar uma leitura incompleta em um corte zero aparentemente válido.
use crate::{guild_source, Error, GuildDocument, GuildId, GuildSource};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::BTreeMap;

#[derive(Deserialize, Serialize)]
pub(super) struct Record {
    guild_id: GuildId,
    #[serde(default)]
    dashboard_revision: u64,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    dashboard_section_revisions: BTreeMap<String, u64>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    dashboard_changed_sections: Vec<String>,
    #[serde(flatten)]
    fields: BTreeMap<String, Value>,
}

impl GuildDocument {
    // Na saída, serde(flatten) reúne as preferências e os campos do registro.
    // Uma preferência de mesmo nome poderia substituir um carimbo ao restaurar.
    pub(super) fn shadows_record_fields(&self) -> bool {
        [
            "guild_id",
            "dashboard_revision",
            "dashboard_section_revisions",
            "dashboard_changed_sections",
            "tts_enabled",
            "tts_last_disabled_revision",
        ]
        .iter()
        .any(|&key| self.extra.contains_key(key))
    }
}

impl TryFrom<Record> for GuildDocument {
    type Error = Error;

    fn try_from(mut record: Record) -> Result<Self, Error> {
        // Tanto a fonte direta quanto o lote produzem a mesma imagem.
        // A reconfirmação continua comparando o documento inteiro.
        if matches!(
            guild_source(record.fields.get("type"), record.fields.get("user_id")),
            Some(GuildSource::Legacy)
        ) {
            record.fields.insert("type".into(), Value::from("guild"));
        }
        let enabled = record.fields.remove("tts_enabled");
        let cut = record.fields.remove("tts_last_disabled_revision");
        Ok(Self {
            guild_id: record.guild_id,
            dashboard_revision: record.dashboard_revision,
            dashboard_section_revisions: record.dashboard_section_revisions,
            dashboard_changed_sections: record.dashboard_changed_sections,
            enabled_present: enabled.is_some(),
            cut_present: cut.is_some(),
            tts_enabled: enabled
                .unwrap_or(Value::Bool(true))
                .as_bool()
                .ok_or(Error::InvalidDocument)?,
            tts_last_disabled_revision: cut
                .unwrap_or(Value::from(0))
                .as_u64()
                .ok_or(Error::InvalidDocument)?,
            extra: record.fields,
        })
    }
}

impl From<GuildDocument> for Record {
    fn from(doc: GuildDocument) -> Self {
        let mut fields = doc.extra;
        if doc.enabled_present || !doc.tts_enabled {
            fields.insert("tts_enabled".into(), doc.tts_enabled.into());
        }
        if doc.cut_present || doc.tts_last_disabled_revision != 0 {
            fields.insert(
                "tts_last_disabled_revision".into(),
                doc.tts_last_disabled_revision.into(),
            );
        }
        Self {
            guild_id: doc.guild_id,
            dashboard_revision: doc.dashboard_revision,
            dashboard_section_revisions: doc.dashboard_section_revisions,
            dashboard_changed_sections: doc.dashboard_changed_sections,
            fields,
        }
    }
}
