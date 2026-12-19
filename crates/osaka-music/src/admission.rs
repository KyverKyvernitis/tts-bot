//! The queue and the first mixer frame share an ordered event stream.
//! A sent reservation keeps its original revision even if TTS is re-enabled.

use crate::playback::Reject;
use serde::{Deserialize, Serialize};

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct QueueState {
    pub revision: u64,
    pub last_disabled: u64,
    pub enabled: bool,
    pub generation: u64,
}

impl Default for QueueState {
    fn default() -> Self {
        Self {
            revision: 0,
            last_disabled: 0,
            enabled: true,
            generation: 0,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Admission {
    /// The queue supplies a token for reserved speech. Direct plays have none.
    pub token: Option<u64>,
    pub revision: u64,
    pub generation: u64,
}

impl QueueState {
    pub fn admission(self, token: Option<u64>) -> Admission {
        Admission {
            token,
            revision: self.revision,
            generation: self.generation,
        }
    }

    pub fn permits(self, admission: Admission) -> bool {
        self.enabled
            && admission.generation == self.generation
            && admission.revision >= self.last_disabled
            && admission.revision <= self.revision
    }
}

#[derive(Default, Serialize, Deserialize)]
pub(crate) struct Gate {
    pub current: QueueState,
    initialized: bool,
    suspended: bool,
    // Keep both recovery requirements separate from the last coherent state.
    // Earlier snapshots only stored the suspension flag.
    #[serde(default)]
    recovery_revision: Option<u64>,
    #[serde(default)]
    recovery_generation: u64,
}

impl Gate {
    pub fn observe(&mut self, next: QueueState) -> Result<(), Reject> {
        let old = self.current;
        // A retired queue cannot raise the panel revision we wait for.
        if next.generation < old.generation.max(self.recovery_generation) {
            return Err(Reject::Stale);
        }
        let floor = match self.recovery_revision {
            Some(revision) => old.revision.max(revision),
            // A suspended legacy snapshot lost the rejected revision. At
            // least require progress beyond its last accepted read.
            None if self.suspended => old.revision.checked_add(1).ok_or(Reject::Stale)?,
            None => old.revision,
        };
        // The queue reports a clear independently of the panel read. Keep
        // that generation even if the accompanying read is stale or invalid.
        if next.generation > old.generation {
            self.recovery_generation = next.generation;
            self.recovery_revision = Some(floor);
            self.suspended = true;
        }
        if next.revision < floor {
            return Err(Reject::Stale);
        }
        let incoherent = next.last_disabled > next.revision
            || next.last_disabled < old.last_disabled
            || (next.enabled && next.last_disabled != 0 && next.last_disabled == next.revision)
            || (self.initialized
                && ((next.revision == old.revision && next.enabled != old.enabled)
                    || (next.last_disabled != old.last_disabled
                        && next.last_disabled <= old.revision)
                    || (old.enabled && !next.enabled && next.last_disabled == old.last_disabled)
                    // Like 03B, require an intervening enable before another cut.
                    || (!old.enabled && old.revision.checked_add(1) == Some(next.last_disabled))));
        if incoherent {
            self.suspended = true;
            self.recovery_revision = Some(next.revision);
            return Err(Reject::Invalid);
        }
        *self = Self {
            current: next,
            initialized: true,
            ..Self::default()
        };
        Ok(())
    }

    pub fn permits(&self, admission: Admission) -> bool {
        !self.suspended && self.current.permits(admission)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn legacy_snapshots_preserve_their_suspension_flag() {
        let state = QueueState {
            revision: 7,
            ..QueueState::default()
        };
        for suspended in [true, false] {
            let mut gate: Gate = serde_json::from_value(serde_json::json!({
                "current": state, "initialized": true, "suspended": suspended
            }))
            .unwrap();
            let admission = state.admission(Some(2));
            assert_eq!(gate.permits(admission), !suspended);
            if suspended {
                assert_eq!(gate.observe(state), Err(Reject::Stale));
                assert!(!gate.permits(admission));
            }
            gate.observe(QueueState {
                revision: 8,
                ..state
            })
            .unwrap();
            assert!(gate.permits(admission));
        }
    }

    #[test]
    fn an_explicit_floor_allows_correction_at_the_same_revision_after_restore() {
        for revision in [0, 7] {
            let state = QueueState {
                revision,
                ..QueueState::default()
            };
            let mut gate = Gate::default();
            gate.observe(state).unwrap();
            assert_eq!(
                gate.observe(QueueState {
                    enabled: false,
                    ..state
                }),
                Err(Reject::Invalid)
            );
            let mut restored: Gate =
                serde_json::from_value(serde_json::to_value(gate).unwrap()).unwrap();
            let admission = state.admission(Some(2));
            assert!(!restored.permits(admission));
            restored.observe(state).unwrap();
            assert!(restored.permits(admission));
        }
    }
}
