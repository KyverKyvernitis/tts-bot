//! Uma imagem parcial pode revelar mais de uma revisão de seção e um corte
//! explícito. Guardamos limites de reconciliação, sem aplicar os seus efeitos.
use crate::{guild_source, GuildDocument, GuildId, GuildSource};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(from = "Snapshot", into = "Snapshot")]
pub(super) struct Suspension {
    pub global: u64,
    sections: BTreeMap<String, u64>,
    cuts: BTreeSet<u64>,
    needs_confirmation: bool,
}

// Os ensaios anteriores registravam só a revisão global de cada servidor.
#[derive(Deserialize, Serialize)]
#[serde(untagged)]
enum Snapshot {
    Legacy(u64),
    Current {
        global: u64,
        sections: BTreeMap<String, u64>,
        #[serde(default)]
        cut: u64,
        #[serde(default, skip_serializing_if = "BTreeSet::is_empty")]
        other_cuts: BTreeSet<u64>,
        #[serde(default, skip_serializing_if = "std::ops::Not::not")]
        needs_confirmation: bool,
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
                mut other_cuts,
                needs_confirmation,
            } => {
                if cut != 0 {
                    other_cuts.insert(cut);
                }
                Self {
                    global,
                    sections,
                    cuts: other_cuts,
                    needs_confirmation,
                }
            }
        }
    }
}

impl From<Suspension> for Snapshot {
    fn from(mut floor: Suspension) -> Self {
        // Manter o limite efetivo no campo lido pelos ensaios anteriores.
        let cut = floor.required_cut();
        floor.cuts.remove(&cut);
        Self::Current {
            global: floor.global,
            sections: floor.sections,
            cut,
            other_cuts: floor.cuts,
            needs_confirmation: floor.needs_confirmation,
        }
    }
}

impl GuildDocument {
    // Uma marca mais antiga não revoga um corte confirmado. Um corte posterior
    // ou um estado oposto na mesma revisão de TTS exige nova leitura da fonte.
    fn late_tts_conflict(
        &self,
        global: u64,
        tts: u64,
        enabled: Option<bool>,
        cut: Option<u64>,
    ) -> bool {
        self.enabled_present
            && self.cut_present
            && tts > 0
            && tts <= global
            && tts == self.tts_revision()
            && (enabled.is_some_and(|on| on != self.tts_enabled)
                || cut.is_some_and(|rev| rev > self.tts_last_disabled_revision && rev <= tts))
    }

    pub(super) fn contradicts_active_tts(&self, old: &Self) -> bool {
        self.is_guild_record()
            && old.late_tts_conflict(
                self.dashboard_revision,
                self.tts_revision(),
                self.enabled_present.then_some(self.tts_enabled),
                self.cut_present.then_some(self.tts_last_disabled_revision),
            )
    }
}

impl Suspension {
    // O leitor antigo pode ter consumido eventos e removido todas as marcas.
    pub fn require_confirmation(&mut self) {
        self.needs_confirmation = true;
    }

    pub fn needs_confirmation(&self) -> bool {
        self.needs_confirmation
    }

    // Dois desligamentos precisam de uma revisão entre eles para religar.
    // Avaliar por revisão, inclusive após juntar lotes. Se 9 e 10 chegaram
    // antes de 8, a 8 invalida a 9 e torna a 10 possível novamente.
    fn required_cut(&self) -> u64 {
        self.cuts.iter().copied().fold(0, |last, next| {
            if last == 0 || next - last >= 2 {
                next
            } else {
                last
            }
        })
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
        mut stamps: impl Iterator<Item = (&'a str, u64)>,
        enabled: Option<bool>,
        cut: Option<u64>,
    ) {
        self.global = self.global.max(global);
        let known = previous.map_or(0, |doc| doc.dashboard_revision);
        if global < known {
            if let Some(old) = previous {
                if stamps.any(|(name, rev)| {
                    name == "tts" && old.late_tts_conflict(global, rev, enabled, cut)
                }) {
                    self.require_confirmation();
                }
            }
            return;
        }
        if global == known {
            // Na mesma revisão, uma contradição explícita de TTS exige
            // nova consulta à fonte. Campos ausentes não são valores novos.
            if let Some(old) = previous
                .filter(|old| old.enabled_present && old.cut_present && old.tts_revision() > 0)
            {
                if enabled.is_some_and(|value| value != old.tts_enabled)
                    || cut.is_some_and(|rev| rev <= global && rev != old.tts_last_disabled_revision)
                    || stamps.any(|(name, rev)| {
                        name == "tts" && rev > 0 && rev <= global && rev != old.tts_revision()
                    })
                {
                    self.require_confirmation();
                }
            }
            return;
        }
        // A lista pode anunciar uma seção cujo carimbo individual ainda falta.
        let mut announced_tts = false;
        for name in announced.filter(|name| !name.trim().is_empty()) {
            announced_tts |= name == "tts";
            self.require(name.to_owned(), global);
        }
        let mut tts_revision = 0;
        for (name, revision) in stamps {
            if revision > known && revision <= global && !name.trim().is_empty() {
                self.require(name.to_owned(), revision);
                if name == "tts" {
                    tts_revision = revision;
                }
            }
        }
        // Anúncio, desligamento e marca da mesma escrita exigem confirmação
        // mesmo com carimbo ilegível ou futuro. Só a revisão global vale aqui.
        if announced_tts && enabled == Some(false) && cut == Some(global) {
            tts_revision = global;
        }
        if let Some(cut) = cut {
            if cut <= known
                || cut > tts_revision
                || (enabled == Some(true) && cut == tts_revision)
                || (previous.is_some_and(|doc| !doc.tts_enabled) && cut == known + 1)
            {
                return;
            }
            self.cuts.insert(cut);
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

    // Sem revisão global legível, um indício de desligamento pede a fonte
    // atual. Ele não fornece limites numéricos para a reconciliação.
    fn uncertain_tts(
        previous: Option<&GuildDocument>,
        record: &Value,
        enabled: Option<bool>,
        cut: Option<u64>,
    ) -> bool {
        let active = previous.map_or(0, GuildDocument::tts_revision);
        match record["dashboard_section_revisions"]["tts"].as_u64() {
            Some(tts) if tts < active => false,
            Some(tts) if tts == active => previous.is_some_and(|old| {
                tts > 0
                    && (enabled.is_some_and(|on| on != old.tts_enabled)
                        || cut.is_some_and(|rev| {
                            old.cut_present && rev > old.tts_last_disabled_revision && rev <= tts
                        }))
            }),
            Some(tts) => enabled == Some(false) || cut.is_none_or(|rev| rev > active && rev <= tts),
            None => {
                enabled == Some(false)
                    && cut.is_some_and(|rev| rev > active)
                    && record["dashboard_changed_sections"]
                        .as_array()
                        .is_some_and(|sections| sections.iter().any(|s| s == "tts"))
            }
        }
    }

    /// Mesmo que a conversão falhe no primeiro registro, o lote pode conter
    /// pistas úteis. Como em GuildDocument::from_records, o tipado só é a
    /// fonte dos carimbos quando traz o campo de revisão do painel.
    pub fn from_records(id: GuildId, previous: Option<&GuildDocument>, records: &[Value]) -> Self {
        let known = previous.map_or(0, |doc| doc.dashboard_revision);
        let mut typed: Option<Self> = None;
        let mut legacy: Option<Self> = None;
        let mut typed_revision_readable = false;
        let mut any_revision_readable = false;
        let mut legacy_voice_risk = false;
        let mut unversioned_risk = false;
        for record in records {
            if serde_json::from_value::<GuildId>(record["guild_id"].clone()).ok() != Some(id) {
                continue;
            }
            let Some(source) = guild_source(record.get("type"), record.get("user_id")) else {
                continue;
            };
            let enabled = record["tts_enabled"].as_bool();
            let cut = record["tts_last_disabled_revision"].as_u64();
            let Some(revision) = record.get("dashboard_revision") else {
                // Só consultar esta pista se nenhum registro for dono da revisão.
                unversioned_risk |= Self::uncertain_tts(previous, record, enabled, cut);
                continue;
            };
            let global = revision.as_u64();
            let mut hints = Self::default();
            if let Some(global) = global {
                any_revision_readable = true;
                let announced = record["dashboard_changed_sections"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter_map(Value::as_str);
                let stamps = record["dashboard_section_revisions"]
                    .as_object()
                    .into_iter()
                    .flatten()
                    .filter_map(|(name, rev)| Some((name.as_str(), rev.as_u64()?)));
                hints.record(previous, global, announced, stamps, enabled, cut);
            } else {
                hints.global = known;
                if Self::uncertain_tts(previous, record, enabled, cut) {
                    hints.require_confirmation();
                }
            }
            let slot = match source {
                GuildSource::Typed => {
                    typed_revision_readable |= global.is_some();
                    &mut typed
                }
                GuildSource::Legacy => {
                    // O indício de desligamento e o carimbo de TTS precisam
                    // pertencer ao mesmo registro, mesmo em lotes ambíguos.
                    legacy_voice_risk |= hints.needs_confirmation()
                        || !hints.cuts.is_empty()
                        || (hints.sections.contains_key("tts")
                            && (enabled != Some(true) || cut.is_none()));
                    &mut legacy
                }
            };
            if let Some(floor) = slot {
                floor.merge(hints);
            } else {
                *slot = Some(hints);
            }
        }
        // Uma fonte sem revisão legível não pode ocultar o possível corte
        // de outra nem importar seus carimbos. A fonte atual resolve a dúvida.
        let ambiguous_legacy = typed.is_some() && !typed_revision_readable && legacy_voice_risk;
        let mut owner = typed.or(legacy).unwrap_or_else(|| Self {
            global: known,
            ..Self::default()
        });
        if ambiguous_legacy || (!any_revision_readable && unversioned_risk) {
            owner.require_confirmation();
        }
        owner
    }

    pub fn merge(&mut self, hints: Self) {
        self.global = self.global.max(hints.global);
        self.needs_confirmation |= hints.needs_confirmation;
        self.cuts.extend(hints.cuts);
        for (section, revision) in hints.sections {
            self.require(section, revision);
        }
    }

    /// A imagem já foi validada contra o último estado confirmado. Reunir
    /// apenas o corte antes de decidir permite corrigir 9 para 8 na primeira
    /// leitura, sem exigir carimbos retroativos de uma primeira base legada.
    pub fn reconcile(
        &mut self,
        document: &GuildDocument,
        previous: Option<&GuildDocument>,
    ) -> bool {
        let cut = document.tts_last_disabled_revision;
        if document.cut_present && cut > previous.map_or(0, |doc| doc.dashboard_revision) {
            self.cuts.insert(cut);
        }
        (self.cuts.is_empty() || cut == self.required_cut())
            && self.sections.iter().all(|(section, &minimum)| {
                document.section_revision(section) >= minimum
                    && (section != "tts" || document.cut_present)
            })
    }
}
