//! Recibos de sessões longas. Cada janela cobre um domínio de IDs únicos.
//! Use o mesmo relógio monotônico em milissegundos ao admitir e concluir.
//! Guarde em V apenas o resumo e o estado necessários, sem texto do usuário.
use std::collections::{BTreeMap, BTreeSet};

pub const CAPACITY: usize = 4096;
pub const RETENTION_MS: u64 = 15 * 60 * 1000;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Reject {
    /// Compare a identidade e o resumo originais via `get`.
    Retained,
    /// ID expirado ou abaixo do limite seguro de admissão.
    Stale,
    /// Todos os lugares estão ocupados por operações pendentes.
    Full,
}

struct Entry<V> {
    value: V,
    completed_at: Option<u64>,
}

impl<V> Entry<V> {
    fn expired(&self, now_ms: u64) -> bool {
        self.completed_at
            .is_some_and(|at| now_ms.saturating_sub(at) >= RETENTION_MS)
    }
}

/// Os pendentes não expiram. Cada admissão pode retirar o menor ID concluído,
/// por idade ou capacidade. Um ID alto isolado não deve travar o progresso dos
/// menores. O maior ID retirado impede reexecução depois de esquecer o resumo.
pub struct Window<V> {
    entries: BTreeMap<u64, Entry<V>>,
    completed: BTreeSet<u64>,
    floor: u64,
}

impl<V> Default for Window<V> {
    fn default() -> Self {
        Self {
            entries: BTreeMap::new(),
            completed: BTreeSet::new(),
            floor: 0,
        }
    }
}

impl<V> Window<V> {
    pub fn floor(&self) -> u64 {
        self.floor
    }

    pub fn len(&self) -> usize {
        self.entries.len()
    }

    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }

    /// A admissão decide a validade temporal. A inspeção também vê os
    /// concluídos expirados que ainda aguardam substituição individual.
    pub fn get(&self, id: u64) -> Option<&V> {
        self.entries.get(&id).map(|entry| &entry.value)
    }

    pub fn get_mut(&mut self, id: u64) -> Option<&mut V> {
        self.entries.get_mut(&id).map(|entry| &mut entry.value)
    }

    pub fn is_pending(&self, id: u64) -> bool {
        self.entries
            .get(&id)
            .is_some_and(|entry| entry.completed_at.is_none())
    }

    /// Classifique a repetição mesmo quando não há vaga na fila externa.
    /// O sucesso desta consulta não reserva o ID.
    pub fn check(&self, id: u64, now_ms: u64) -> Result<(), Reject> {
        // Um evento fora de ordem ainda pode estar retido abaixo do piso.
        if let Some(prior) = self.entries.get(&id) {
            return Err(if prior.expired(now_ms) {
                Reject::Stale
            } else {
                Reject::Retained
            });
        }
        // Avalie o piso futuro antes de tocar na fila. Uma entrega tardia
        // pode ser inédita, mas não temos como prová-lo após a expulsão.
        if id <= self.floor {
            return Err(Reject::Stale);
        }
        if self.len() == CAPACITY {
            let lowest = self.completed.first().ok_or(Reject::Full)?;
            if id <= *lowest {
                return Err(Reject::Stale);
            }
        }
        Ok(())
    }

    /// Reserve antes de executar o efeito. Toda recusa deixa a janela intacta
    /// para que o diário só precise reproduzir as admissões bem-sucedidas.
    pub fn admit(&mut self, id: u64, value: V, now_ms: u64) -> Result<(), Reject> {
        self.check(id, now_ms)?;
        // Com espaço, admitir um ID menor não deve elevar o piso até um
        // recibo maior já vencido. A expiração lógica vale mesmo sem remoção.
        let victim = self.completed.first().copied().filter(|old| {
            id > *old && (self.len() == CAPACITY || self.entries[old].expired(now_ms))
        });
        if let Some(old) = victim {
            self.floor = self.floor.max(old);
            self.completed.remove(&old);
            self.entries.remove(&old);
        }
        self.entries.insert(
            id,
            Entry {
                value,
                completed_at: None,
            },
        );
        Ok(())
    }

    /// Só a primeira conclusão inicia o prazo. Uma repetição não o renova.
    pub fn complete(&mut self, id: u64, now_ms: u64) -> bool {
        let Some(entry) = self.entries.get_mut(&id) else {
            return false;
        };
        if entry.completed_at.is_some() {
            return false;
        }
        entry.completed_at = Some(now_ms);
        self.completed.insert(id);
        true
    }

    /// Imagem para compactação. Conclusões por instante e ID, seguidas dos
    /// pendentes. Salve também `floor`. A ordenação só ocorre na captura.
    pub fn records(&self) -> impl Iterator<Item = (u64, &V, Option<u64>)> {
        let mut rows: Vec<_> = self
            .entries
            .iter()
            .map(|(&id, entry)| (id, &entry.value, entry.completed_at))
            .collect();
        rows.sort_unstable_by_key(|&(id, _, at)| (at.is_none(), at, id));
        rows.into_iter()
    }

    /// Recrie a imagem inteira antes de reaplicar o restante do diário.
    /// Traduza os instantes para a base do relógio atual antes de restaurar.
    /// Os pendentes recuperados continuam reservados até decisão explícita.
    pub fn restore(
        floor: u64,
        records: impl IntoIterator<Item = (u64, V, Option<u64>)>,
    ) -> Result<Self, &'static str> {
        let mut window = Self {
            floor,
            ..Self::default()
        };
        let mut last = 0;
        for (id, value, completed_at) in records {
            if id == 0 || window.len() == CAPACITY || window.entries.contains_key(&id) {
                return Err("invalid_receipts");
            }
            if let Some(at) = completed_at {
                if at < last {
                    return Err("invalid_receipt_order");
                }
                last = at;
                window.completed.insert(id);
            }
            window.entries.insert(
                id,
                Entry {
                    value,
                    completed_at,
                },
            );
        }
        Ok(window)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pending_receipts_survive_pressure_and_are_checked_before_the_floor() {
        let mut window = Window::default();
        let high = CAPACITY as u64;
        for id in 1..=high {
            window.admit(id, id, 0).unwrap();
        }
        assert_eq!(window.admit(high + 1, 0, RETENTION_MS), Err(Reject::Full));
        assert_eq!(window.check(1, RETENTION_MS), Err(Reject::Retained));
        assert!(window.complete(high, RETENTION_MS));
        window.admit(high + 1, 0, RETENTION_MS).unwrap();
        assert_eq!(window.floor(), high);
        assert_eq!(window.len(), CAPACITY);
        assert_eq!(window.check(high, RETENTION_MS), Err(Reject::Stale));
        assert_eq!(window.admit(1, 99, RETENTION_MS), Err(Reject::Retained));
        assert_eq!(window.get(1), Some(&1));
        assert!(window.is_pending(1));
        *window.get_mut(1).unwrap() = 42;
        assert!(window.complete(1, RETENTION_MS));
        window.admit(high + 2, 0, RETENTION_MS).unwrap();
        assert_eq!(window.floor(), high);
        assert!(window.get(1).is_none());
    }

    #[test]
    fn ttl_starts_at_completion_and_ages_out_one_record_per_admission() {
        let mut w = Window::default();
        for id in 1..=4 {
            w.admit(id, (), 0).unwrap();
        }
        for id in 1..=3 {
            assert!(w.complete(id, 10));
        }
        let deadline = 10 + RETENTION_MS;
        assert!(!w.complete(1, deadline - 1));
        assert_eq!(w.check(1, deadline - 1), Err(Reject::Retained));
        assert_eq!(w.admit(1, (), deadline), Err(Reject::Stale));
        assert_eq!(w.floor(), 0);
        w.admit(5, (), deadline).unwrap();
        assert_eq!(w.floor(), 1);
        assert_eq!(w.len(), 4);
        assert_eq!(w.check(3, deadline), Err(Reject::Stale));
        assert_eq!(w.check(4, deadline), Err(Reject::Retained));
        w.admit(6, (), deadline).unwrap();
        assert_eq!(w.floor(), 2);
        assert_eq!(w.len(), 4);
    }

    #[test]
    fn rejecting_a_late_arrival_never_advances_the_floor_or_changes_recovery() {
        let mut w = Window::default();
        for id in 2..=CAPACITY as u64 + 1 {
            w.admit(id, id, 0).unwrap();
        }
        // Ordem de conclusão diferente da ordem de admissão, no mesmo ms.
        w.complete(9, 1);
        w.complete(2, 1);
        for id in [0, 1] {
            assert_eq!(w.check(id, 1), Err(Reject::Stale));
            assert_eq!(w.admit(id, id, 1), Err(Reject::Stale));
        }
        assert_eq!(w.floor(), 0);
        assert_eq!(w.get(9), Some(&9));
        w.admit(5000, 5000, 1).unwrap();
        assert_eq!(w.floor(), 2);
        let image = w.records().map(|(id, &value, at)| (id, value, at));
        let mut restored = Window::restore(w.floor(), image).unwrap();
        for window in [&mut w, &mut restored] {
            assert_eq!(window.check(1, 1), Err(Reject::Stale));
            assert_eq!(window.check(9, 1), Err(Reject::Retained));
            assert!(window.is_pending(3));
            window.admit(5001, 5001, 1).unwrap();
            assert_eq!(window.floor(), 9);
            assert_eq!(window.check(2, 1), Err(Reject::Stale));
            assert_eq!(window.check(3, 1), Err(Reject::Retained));
        }
        assert!(w.records().eq(restored.records()));
    }

    #[test]
    fn one_maximum_id_cannot_stop_smaller_events_under_pressure_or_after_expiry() {
        for now in [0, RETENTION_MS] {
            let mut w = Window::default();
            w.admit(u64::MAX, (), 0).unwrap();
            assert!(w.complete(u64::MAX, 0));
            for id in 1..=20_000 {
                w.admit(id, (), now).unwrap();
                assert!(w.complete(id, now));
                assert_eq!(w.floor(), id.saturating_sub(CAPACITY as u64 - 1));
            }
            assert_eq!(w.len(), CAPACITY);
            assert_eq!(
                w.check(u64::MAX, now),
                Err(if now == 0 {
                    Reject::Retained
                } else {
                    Reject::Stale
                })
            );
        }
    }

    #[test]
    fn an_expired_high_id_does_not_skip_a_younger_small_id() {
        let mut w = Window::default();
        for (id, at) in [(100, 11), (10, 12)] {
            w.admit(id, id, at).unwrap();
            assert!(w.complete(id, at));
        }
        let now = 11 + RETENTION_MS;
        w.admit(101, 101, now).unwrap();
        assert_eq!(w.floor(), 0);
        assert_eq!(w.check(100, now), Err(Reject::Stale));
        assert_eq!(w.check(10, now), Err(Reject::Retained));
        w.admit(5, 5, now + 1).unwrap();
        assert_eq!(w.floor(), 0);
        w.admit(20, 20, now + 1).unwrap();
        assert_eq!(w.floor(), 10);
        assert!(w.is_pending(5));
        assert_eq!(w.get(100), Some(&100));
    }

    #[test]
    fn restore_rejects_an_invalid_image_instead_of_dropping_individual_records() {
        assert!(Window::restore(0, [(0, (), None)]).is_err());
        assert!(Window::restore(0, [(1, (), None), (1, (), Some(1))]).is_err());
        assert!(Window::restore(0, [(1, (), Some(2)), (2, (), Some(1))]).is_err());
        assert!(Window::restore(0, (1..=CAPACITY as u64 + 1).map(|i| (i, (), None))).is_err());
    }
}
