//! Uma imagem parcial pode revelar mais de uma revisão de seção e um corte
//! explícito. Guardamos limites de reconciliação, sem aplicar os seus efeitos.
use crate::{GuildDocument, GuildId};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::BTreeMap;

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(from = "Snapshot")]
pub(super) struct Suspension {
    pub global: u64,
    sections: BTreeMap<String, u64>,
    cut: u64,
}

// Os ensaios anteriores registravam só a revisão global de cada servidor.
#[derive(Deserialize)]
#[serde(untagged)]
enum Snapshot {
    Legacy(u64),
    Current {
        global: u64,
        sections: BTreeMap<String, u64>,
        #[serde(default)]
        cut: u64,
    },
}

impl From<Snapshot> for Suspension {
    fn from(value: Snapshot) -> Self {
        match value {
            Snapshot::Legacy(global) => Self {
                global,
                ..Self::default()
            },
            Snapshot::Current {
                global,
                sections,
                cut,
            } => Self {
                global,
                sections,
                cut,
            },
        }
    }
}

impl Suspension {
    // Dois desligamentos exigem pelo menos uma revisão para religar.
    // Uma marca incompatível não pode impedir a correção na mesma revisão.
    fn accepts_cut(&self, cut: u64) -> bool {
        self.cut == 0 || cut == self.cut || cut.saturating_sub(self.cut) >= 2
    }

    fn require(&mut self, section: String, revision: u64) {
        let floor = self.sections.entry(section).or_default();
        *floor = (*floor).max(revision);
    }

    fn record<'a>(
        &mut self,
        previous: Option<&GuildDocument>,
        global: u64,
        announced: impl Iterator<Item = &'a str>,
        stamps: impl Iterator<Item = (&'a str, u64)>,
        enabled: Option<bool>,
        cut: Option<u64>,
    ) {
        self.global = self.global.max(global);
        let known = previous.map_or(0, |doc| doc.dashboard_revision);
        if global <= known {
            return;
        }
        // A lista pode anunciar uma seção cujo carimbo individual ainda falta.
        let mut announced_tts = false;
        for name in announced.filter(|name| !name.trim().is_empty()) {
            announced_tts |= name == "tts";
            self.require(name.to_owned(), global);
        }
        let mut tts_revision = 0;
        let mut has_tts_stamp = false;
        for (name, revision) in stamps {
            has_tts_stamp |= name == "tts";
            if revision > known && revision <= global && !name.trim().is_empty() {
                self.require(name.to_owned(), revision);
                if name == "tts" {
                    tts_revision = revision;
                }
            }
        }
        // Sem carimbo TTS, exigir a confirmação do desligamento anunciado somente
        // se valor e marca explícitos concordarem com a revisão global.
        if !has_tts_stamp && announced_tts && enabled == Some(false) && cut == Some(global) {
            tts_revision = global;
        }
        if let Some(cut) = cut {
            if cut <= known
                || cut > tts_revision
                || !self.accepts_cut(cut)
                || (enabled == Some(true) && cut == tts_revision)
                || (previous.is_some_and(|doc| !doc.tts_enabled) && cut == known + 1)
            {
                return;
            }
            self.cut = cut;
        }
    }

    pub fn include(&mut self, document: &GuildDocument, previous: Option<&GuildDocument>) {
        self.record(
            previous,
            document.dashboard_revision,
            document
                .dashboard_changed_sections
                .iter()
                .map(String::as_str),
            document
                .dashboard_section_revisions
                .iter()
                .map(|(s, &r)| (s.as_str(), r)),
            document.enabled_present.then_some(document.tts_enabled),
            document
                .cut_present
                .then_some(document.tts_last_disabled_revision),
        );
    }

    /// Mesmo que a conversão falhe no primeiro registro, o lote pode conter
    /// pistas úteis. Como em GuildDocument::from_records, o tipado só é a
    /// fonte dos carimbos quando traz o campo de revisão do painel.
    pub fn from_records(id: GuildId, previous: Option<&GuildDocument>, records: &[Value]) -> Self {
        let known = previous.map_or(0, |doc| doc.dashboard_revision);
        let mut typed = None;
        let mut legacy = None;
        for record in records {
            if !record["user_id"].is_null()
                || serde_json::from_value::<GuildId>(record["guild_id"].clone()).ok() != Some(id)
            {
                continue;
            }
            let source = match record.get("type") {
                Some(kind) if kind == "guild" && record.get("dashboard_revision").is_some() => {
                    &mut typed
                }
                None => &mut legacy,
                _ => continue,
            };
            let floor = source.get_or_insert_with(Self::default);
            let Some(global) = record["dashboard_revision"].as_u64() else {
                floor.global = floor.global.max(known);
                continue;
            };
            let announced = record["dashboard_changed_sections"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(Value::as_str);
            let stamps = record["dashboard_section_revisions"]
                .as_object()
                .into_iter()
                .flatten()
                // O zero distingue um carimbo inválido de uma chave ausente.
                .map(|(name, rev)| (name.as_str(), rev.as_u64().unwrap_or(0)));
            floor.record(
                previous,
                global,
                announced,
                stamps,
                record["tts_enabled"].as_bool(),
                record["tts_last_disabled_revision"].as_u64(),
            );
        }
        typed.or(legacy).unwrap_or_else(|| Self {
            global: known,
            ..Self::default()
        })
    }

    pub fn merge(&mut self, hints: Self) {
        self.global = self.global.max(hints.global);
        if self.accepts_cut(hints.cut) {
            self.cut = hints.cut;
        }
        for (section, revision) in hints.sections {
            self.require(section, revision);
        }
    }

    pub fn covered_by(&self, document: &GuildDocument) -> bool {
        self.accepts_cut(document.tts_last_disabled_revision)
            && self.sections.iter().all(|(section, &minimum)| {
                document.section_revision(section) >= minimum
                    && (section != "tts" || document.cut_present)
            })
    }
}
