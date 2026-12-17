//! Comparação sem efeitos do campo `tts.enabled` do painel.
//!
//! A entrada é o objeto `updates` já decodificado, na ordem de `Object.entries`,
//! antes do corte em 250 campos. Autorização, persistência e a resposta HTTP
//! completa continuam a cargo do serviço existente.

#![forbid(unsafe_code)]

const FIELD: &str = "tts.enabled";
const LIMIT: usize = 250;

/// Valor JSON após a conversão de números para o tipo Number do JavaScript.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum RawValue<'a> {
    Bool(bool),
    Number(f64),
    Text(&'a str),
    Null,
    Array,
    Object,
}

impl RawValue<'_> {
    fn enabled(self) -> bool {
        match self {
            Self::Bool(value) => value,
            Self::Number(value) => value == 1.0,
            Self::Text(value) => matches!(value, "true" | "1"),
            Self::Null | Self::Array | Self::Object => false,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Entry<'a> {
    /// Usar também quando não se conhece a classificação de uma chave.
    Field(&'a str, RawValue<'a>),
    /// Somente para chaves confirmadas como ausentes do catálogo do painel.
    /// A entrada ainda ocupa uma das 250 posições.
    NotInCatalog,
}

/// Recorte da decisão esperada. A revisão efetiva é atribuída pelo escritor.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Projection {
    pub tts_enabled: bool,
    pub saved: &'static [&'static str],
    pub changed_sections: &'static [&'static str],
    /// Contrato v1. Só uma transição de ligado para desligado avança a marca.
    pub mark_disabled: bool,
}

impl Projection {
    pub fn requests_revision(&self) -> bool {
        !self.saved.is_empty()
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Decision {
    Compare(Projection),
    /// Deixar o lote inteiro com o serviço existente, sem decisão parcial.
    Delegate,
}

/// `current` é o valor efetivo na leitura de referência do servidor.
/// Não aplicar esta projeção a um estado que tenha mudado desde a leitura.
#[must_use]
pub fn plan_tts_enabled(current: bool, updates: &[Entry<'_>]) -> Decision {
    let mut proposed = None;
    let mut seen = false;
    for (index, entry) in updates.iter().copied().enumerate() {
        match entry {
            Entry::NotInCatalog => {}
            // O serviço valida tts.voice antes de limitar as entradas.
            Entry::Field("tts.voice", _) => return Decision::Delegate,
            Entry::Field(FIELD, value) => {
                // Object.entries nunca emite duas vezes a mesma chave.
                if seen {
                    return Decision::Delegate;
                }
                seen = true;
                if index < LIMIT {
                    proposed = Some(value.enabled());
                }
            }
            Entry::Field(_, _) if index < LIMIT => return Decision::Delegate,
            Entry::Field(_, _) => {}
        }
    }

    Decision::Compare(match proposed {
        Some(enabled) => Projection {
            tts_enabled: enabled,
            saved: &[FIELD],
            changed_sections: &["tts"],
            mark_disabled: current && !enabled,
        },
        None => Projection {
            tts_enabled: current,
            saved: &[],
            changed_sections: &[],
            mark_disabled: false,
        },
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use Entry::{Field, NotInCatalog};
    use RawValue::{Array, Bool, Null, Number, Object, Text};

    fn compare(current: bool, updates: &[Entry<'_>]) -> Projection {
        match plan_tts_enabled(current, updates) {
            Decision::Compare(projection) => projection,
            Decision::Delegate => panic!("esperava uma projeção de TTS"),
        }
    }

    #[test]
    fn accepts_exactly_the_legacy_true_values() {
        for raw in [Bool(true), Number(1.0), Text("1"), Text("true")] {
            let result = compare(false, &[Field(FIELD, raw)]);
            assert!(result.tts_enabled, "{raw:?}");
            assert!(!result.mark_disabled);
        }
    }

    #[test]
    fn does_not_trim_cast_or_apply_truthiness() {
        for raw in [
            Bool(false),
            Number(0.0),
            Number(2.0),
            Number(1.0 + f64::EPSILON),
            Text("TRUE"),
            Text(" true "),
            Text("01"),
            Text("1.0"),
            Null,
            Array,
            Object,
        ] {
            assert!(!compare(true, &[Field(FIELD, raw)]).tts_enabled, "{raw:?}");
        }
    }

    #[test]
    fn repeats_request_a_revision_but_only_the_first_disable_marks_a_cut() {
        let off = [Field(FIELD, Bool(false))];
        let first = compare(true, &off);
        let second = compare(first.tts_enabled, &off);
        let on = compare(second.tts_enabled, &[Field(FIELD, Bool(true))]);
        for result in [first, second, on] {
            assert_eq!(result.saved, &["tts.enabled"]);
            assert_eq!(result.changed_sections, &["tts"]);
            assert!(result.requests_revision());
        }
        assert!(first.mark_disabled);
        assert!(!second.mark_disabled);
        assert!(!on.mark_disabled);
        assert!(on.tts_enabled);
    }

    #[test]
    fn no_recognized_field_keeps_the_current_value_without_a_revision() {
        for current in [true, false] {
            for updates in [&[][..], &[NotInCatalog][..]] {
                let result = compare(current, updates);
                assert_eq!(result.tts_enabled, current);
                assert!(result.saved.is_empty());
                assert!(result.changed_sections.is_empty());
                assert!(!result.requests_revision());
                assert!(!result.mark_disabled);
            }
        }
    }

    #[test]
    fn counts_unrecognized_entries_before_deciding() {
        let mut entries = [NotInCatalog; 251];
        entries[249] = Field(FIELD, Bool(false));
        assert!(compare(true, &entries).mark_disabled);
        entries.swap(249, 250);
        let skipped = compare(true, &entries);
        assert!(skipped.tts_enabled);
        assert!(!skipped.requests_revision());
    }

    #[test]
    fn delegates_the_whole_batch_if_another_field_might_invalidate_it() {
        let off = Field(FIELD, Bool(false));
        let forms = Field("forms.enabled", Bool(true));
        for updates in [[off, forms], [forms, off], [off, off]] {
            assert_eq!(plan_tts_enabled(true, &updates), Decision::Delegate);
        }
        let unclassified = [Field("new.key", Null)];
        assert_eq!(plan_tts_enabled(true, &unclassified), Decision::Delegate);
    }

    #[test]
    fn edge_voice_is_prevalidated_even_after_the_limit() {
        let mut entries = [NotInCatalog; 251];
        entries[0] = Field(FIELD, Bool(false));
        entries[250] = Field("forms.enabled", Bool(true));
        assert!(compare(true, &entries).mark_disabled);
        entries[250] = Field("tts.voice", Text("voz"));
        assert_eq!(plan_tts_enabled(true, &entries), Decision::Delegate);
    }
}
