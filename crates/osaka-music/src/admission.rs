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
}

impl Gate {
    pub fn observe(&mut self, next: QueueState) -> Result<(), Reject> {
        let old = self.current;
        if next.revision < old.revision || next.generation < old.generation {
            return Err(Reject::Stale);
        }
        let incoherent = next.last_disabled > next.revision
            || next.last_disabled < old.last_disabled
            || (next.enabled && next.last_disabled != 0 && next.last_disabled == next.revision)
            || (self.initialized
                && ((next.revision == old.revision && next.enabled != old.enabled)
                    || (next.last_disabled != old.last_disabled
                        && next.last_disabled <= old.revision)
                    || (old.enabled && !next.enabled && next.last_disabled == old.last_disabled)));
        if incoherent {
            self.suspended = true;
            return Err(Reject::Invalid);
        }
        self.current = next;
        self.initialized = true;
        self.suspended = false;
        Ok(())
    }

    pub fn permits(&self, admission: Admission) -> bool {
        !self.suspended && self.current.permits(admission)
    }
}
