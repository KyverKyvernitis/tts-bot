//! Deterministic model for one guild. The caller orders writes and first frames
//! and supplies the authoritative snapshot at each admission and first frame.
//! Tokens, discard history and receipts live for one finite comparison trace.

use std::collections::HashMap;
use tts_policy::pending::{Entry, PendingQueue};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Snapshot {
    pub revision: u64,
    pub tts_revision: u64,
    pub enabled: bool,
    /// Zero means that no disable transition has been recorded.
    pub last_disabled: u64,
}

impl Snapshot {
    fn validate(self, previous: Option<Self>) -> Result<(), String> {
        if self.tts_revision > self.revision
            || self.last_disabled > self.tts_revision
            || (self.enabled && self.last_disabled != 0 && self.last_disabled == self.tts_revision)
        {
            return Err("inconsistent TTS snapshot".into());
        }
        if let Some(old) = previous {
            if (self.tts_revision != old.tts_revision && self.tts_revision <= old.revision)
                || (self.last_disabled != old.last_disabled && self.last_disabled <= old.revision)
                || (self.enabled != old.enabled && self.tts_revision == old.tts_revision)
                || (old.enabled && !self.enabled && self.last_disabled == old.last_disabled)
            {
                return Err("inconsistent TTS transition".into());
            }
        }
        Ok(())
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Stamp {
    pub admission_revision: u64,
    pub queue_generation: u64,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct CutReceipt {
    pub tts_revision: u64,
    /// Original result, including on redelivery. Replaying it releases nothing.
    pub discarded: Vec<u64>,
}

#[derive(Debug, Default, PartialEq, Eq)]
pub struct Admission {
    pub accepted: bool,
    pub deduplicated: bool,
    /// Includes a rejected oversize group even when no existing item was evicted.
    pub dropped_count: usize,
    pub evicted: Vec<u64>,
}

struct Reservation {
    token: u64,
    ready: bool,
}

pub struct GuildQueue {
    capacity: usize,
    pending: Option<PendingQueue>,
    reservation: Option<Reservation>,
    current: Option<u64>,
    cancelling: bool,
    generation: u64,
    stamps: HashMap<u64, Stamp>,
    observed_revision: u64,
    applied: Option<Snapshot>,
    receipts: HashMap<u64, CutReceipt>,
    discarded: Vec<u64>,
}

impl GuildQueue {
    pub fn new(capacity: usize) -> Result<Self, String> {
        if capacity == 0 {
            return Err("queue capacity must be positive".into());
        }
        Ok(Self {
            capacity,
            pending: None,
            reservation: None,
            current: None,
            cancelling: false,
            generation: 0,
            stamps: HashMap::new(),
            observed_revision: 0,
            applied: None,
            receipts: HashMap::new(),
            discarded: Vec::new(),
        })
    }

    /// Apply at most once per TTS section revision, independently of other edits.
    pub fn observe(&mut self, state: Snapshot) -> Result<CutReceipt, String> {
        if state.revision < self.observed_revision {
            return self
                .receipt(state.tts_revision)
                .cloned()
                .ok_or_else(|| "unconfirmed stale snapshot".into());
        }
        // Even an inconsistent newer read fences off starts on the old revision.
        self.observed_revision = state.revision;
        state.validate(self.applied)?;
        if let Some(receipt) = self.receipts.get(&state.tts_revision) {
            self.applied = Some(state);
            return Ok(receipt.clone());
        }
        let before = self.discarded.len();
        if self.applied.is_some() {
            self.discard_invalid(state.last_disabled);
        }
        let receipt = CutReceipt {
            tts_revision: state.tts_revision,
            discarded: self.discarded[before..].to_vec(),
        };
        self.applied = Some(state);
        self.receipts.insert(state.tts_revision, receipt.clone());
        Ok(receipt)
    }

    fn reconcile(&mut self, state: Snapshot) -> Result<bool, String> {
        if state.revision < self.observed_revision {
            return Err("fresh TTS snapshot required".into());
        }
        if self.applied != Some(state) {
            self.observe(state)?;
        }
        Ok(state.enabled && !self.cancelling)
    }

    /// A reservation is already outside PendingQueue. Release it first, then
    /// drain the invalid prefix. Stamps are monotonic because admission is fenced.
    fn discard_invalid(&mut self, cut: u64) {
        let invalid = |token| {
            let stamp = self.stamps[&token];
            stamp.admission_revision < cut || stamp.queue_generation != self.generation
        };
        if let Some(token) = self.reserved().filter(|&t| invalid(t)) {
            self.reservation = None;
            self.discarded.push(token);
        }
        if let Some(queue) = &mut self.pending {
            for token in queue.tokens() {
                if !invalid(token) {
                    break;
                }
                let removed = queue.pop();
                debug_assert_eq!(removed, Some(token));
                self.discarded.push(token);
            }
        }
    }

    /// Delegate grouping, capacity and signature deduplication to tts-policy.
    /// A token, unlike a signature, cannot be recycled within this trace.
    pub fn admit(&mut self, state: Snapshot, entries: Vec<Entry>) -> Result<Admission, String> {
        if !self.reconcile(state)? || entries.is_empty() {
            return Ok(Admission::default());
        }
        let tokens: Vec<_> = entries.iter().map(|e| e.token).collect();
        if tokens.iter().any(|t| self.stamps.contains_key(t)) {
            return Err("token already admitted".into());
        }
        let report = if let Some(queue) = &mut self.pending {
            queue.admit(entries)?
        } else {
            let mut queue = PendingQueue::new(self.capacity)?;
            queue.set_generation(self.generation)?;
            let report = queue.admit(entries)?;
            if report["accepted"] == true {
                self.pending = Some(queue);
            }
            report
        };
        let admission = Admission {
            accepted: report["accepted"] == true,
            deduplicated: report["deduplicated"] == true,
            dropped_count: report["dropped_count"]
                .as_u64()
                .and_then(|count| usize::try_from(count).ok())
                .expect("PendingQueue reports a usize count"),
            evicted: report["dropped"]
                .as_array()
                .expect("PendingQueue returns a token list")
                .iter()
                .map(|v| v.as_u64().expect("PendingQueue tokens are u64"))
                .collect(),
        };
        if admission.accepted {
            let stamp = Stamp {
                admission_revision: state.revision,
                queue_generation: self.generation,
            };
            self.stamps.extend(tokens.into_iter().map(|t| (t, stamp)));
            self.discarded.extend_from_slice(&admission.evicted);
        }
        Ok(admission)
    }

    pub fn reserve(&mut self) -> Option<u64> {
        if self.suspended() || self.reservation.is_some() {
            return None;
        }
        let token = self.pending.as_mut()?.pop()?;
        self.reservation = Some(Reservation {
            token,
            ready: false,
        });
        Some(token)
    }

    pub fn prepared(&mut self, token: u64) -> bool {
        if let Some(r) = &mut self.reservation {
            if r.token == token && !r.ready {
                r.ready = true;
                return true;
            }
        }
        false
    }

    pub fn abort_reservation(&mut self, token: u64) -> bool {
        if !self.release_reservation(token) {
            return false;
        }
        self.discarded.push(token);
        true
    }

    pub(crate) fn release_reservation(&mut self, token: u64) -> bool {
        if self.reserved() != Some(token) {
            return false;
        }
        self.reservation = None;
        true
    }

    pub(crate) fn can_start(&mut self, state: Snapshot, token: u64) -> Result<bool, String> {
        Ok(self.reconcile(state)?
            && self.current.is_none()
            && self
                .reservation
                .as_ref()
                .is_some_and(|r| r.token == token && r.ready))
    }

    /// The first consumed frame, not the completion of synthesis, starts speech.
    pub fn try_start(&mut self, state: Snapshot, token: u64) -> Result<bool, String> {
        if !self.can_start(state, token)? {
            return Ok(false);
        }
        self.reservation = None;
        self.current = Some(token);
        Ok(true)
    }

    pub fn finish(&mut self, token: u64) -> bool {
        if self.cancelling || self.current != Some(token) {
            return false;
        }
        self.current = None;
        true
    }

    /// Return only the token whose original executor must confirm cancellation.
    /// The queue generation is independent of the voice session generation.
    pub fn clear(&mut self) -> Option<u64> {
        if self.cancelling {
            return None;
        }
        self.generation += 1;
        if let Some(queue) = &mut self.pending {
            queue
                .set_generation(self.generation)
                .expect("queue generation only advances");
        }
        self.discard_invalid(0);
        self.cancelling = self.current.is_some();
        self.current
    }

    pub fn confirm_cancel(&mut self, token: u64) -> bool {
        if !self.cancelling || self.current != Some(token) {
            return false;
        }
        self.cancelling = false;
        self.current = None;
        true
    }

    pub fn suspended(&self) -> bool {
        self.cancelling || self.applied.map(|s| s.revision) != Some(self.observed_revision)
    }

    pub fn snapshot(&self) -> Option<Snapshot> {
        self.applied
    }

    pub fn receipt(&self, tts_revision: u64) -> Option<&CutReceipt> {
        self.receipts.get(&tts_revision)
    }

    pub fn stamp(&self, token: u64) -> Option<Stamp> {
        self.stamps.get(&token).copied()
    }

    pub fn generation(&self) -> u64 {
        self.generation
    }

    pub fn allocated(&self) -> bool {
        self.pending.is_some()
    }

    pub fn current(&self) -> Option<u64> {
        self.current
    }

    pub fn reserved(&self) -> Option<u64> {
        self.reservation.as_ref().map(|r| r.token)
    }

    pub fn next(&self) -> Option<u64> {
        self.reserved().or_else(|| self.pending().first().copied())
    }

    pub fn pending(&self) -> Vec<u64> {
        self.pending
            .as_ref()
            .map(PendingQueue::tokens)
            .unwrap_or_default()
    }

    pub fn discarded(&self) -> &[u64] {
        &self.discarded
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const ON: Snapshot = Snapshot {
        revision: 7,
        tts_revision: 7,
        enabled: true,
        last_disabled: 0,
    };

    fn item(token: u64, group: &str) -> Entry {
        Entry {
            token,
            group: group.into(),
            signature: token.to_string(),
        }
    }

    #[test]
    fn matches_native_groups_duplicates_and_capacity() {
        let mut q = GuildQueue::new(3).unwrap();
        let mut policy = PendingQueue::new(3).unwrap();
        let duplicate = Entry {
            signature: "1".into(),
            ..item(4, "duplicate")
        };
        let too_large = (4..8).map(|i| item(i, "large")).collect();
        let groups = [
            vec![item(1, "a"), item(2, "a"), item(3, "b")],
            vec![duplicate],
            too_large,
            vec![item(4, "c"), item(5, "c")],
        ];
        for group in groups {
            let expected = policy.admit(group.clone()).unwrap();
            let result = q.admit(ON, group).unwrap();
            assert_eq!(expected["accepted"], result.accepted);
            assert_eq!(expected["deduplicated"], result.deduplicated);
            assert_eq!(expected["dropped_count"], result.dropped_count);
            assert_eq!(expected["dropped"], serde_json::json!(result.evicted));
            assert_eq!(q.pending(), policy.tokens());
        }
        assert_eq!(q.discarded(), &[1, 2]);
        assert_eq!(q.pending(), [3, 4, 5]);
    }

    #[test]
    fn inconsistent_snapshot_fences_old_admissions_and_ready_audio() {
        let mut q = GuildQueue::new(1).unwrap();
        q.admit(ON, vec![item(1, "a")]).unwrap();
        assert_eq!(q.reserve(), Some(1));
        assert!(q.prepared(1));
        let missing_cut = Snapshot {
            revision: 8,
            tts_revision: 8,
            enabled: false,
            last_disabled: 0,
        };
        assert!(q.observe(missing_cut).is_err());
        assert!(q.suspended());
        assert_eq!(q.snapshot(), Some(ON));
        assert!(q.receipt(8).is_none());
        assert!(q.admit(ON, vec![item(2, "b")]).is_err());
        assert!(q.try_start(ON, 1).is_err());
        assert_eq!(q.reserved(), Some(1));

        let valid = Snapshot {
            revision: 9,
            tts_revision: 9,
            last_disabled: 8,
            ..ON
        };
        assert!(!q.try_start(valid, 1).unwrap());
        assert!(!q.suspended());
        assert_eq!(q.discarded(), &[1]);
        assert!(q
            .observe(Snapshot {
                last_disabled: 0,
                ..valid
            })
            .is_err());
        assert_eq!(q.snapshot(), Some(valid));
    }

    #[test]
    fn failed_preparation_releases_only_its_token_once() {
        let mut q = GuildQueue::new(2).unwrap();
        q.admit(ON, vec![item(1, "a"), item(2, "b")]).unwrap();
        assert_eq!(q.reserve(), Some(1));
        assert!(!q.try_start(ON, 1).unwrap());
        assert!(q.abort_reservation(1));
        assert_eq!(q.reserve(), Some(2));
        assert!(!q.abort_reservation(1));
        assert!(!q.prepared(1));
        assert_eq!(q.discarded(), &[1]);
        assert_eq!(q.reserved(), Some(2));
        assert!(q.admit(ON, vec![item(1, "c")]).is_err());
    }

    #[test]
    fn cancellation_fences_admission_until_matching_ack() {
        let mut q = GuildQueue::new(2).unwrap();
        q.admit(ON, vec![item(1, "a"), item(2, "b")]).unwrap();
        assert_eq!(q.reserve(), Some(1));
        assert!(q.prepared(1));
        assert!(q.try_start(ON, 1).unwrap());
        assert_eq!(q.reserve(), Some(2));
        assert_eq!(q.clear(), Some(1));
        assert_eq!(q.clear(), None);
        assert!(!q.confirm_cancel(2));
        assert!(!q.finish(1));
        assert!(!q.admit(ON, vec![item(3, "c")]).unwrap().accepted);
        assert!(q.confirm_cancel(1));
        assert!(!q.confirm_cancel(1));
        assert!(q.admit(ON, vec![item(3, "c")]).unwrap().accepted);
        assert_eq!(q.stamp(3).unwrap().queue_generation, 1);
        assert_eq!(q.discarded(), &[2]);
        assert_eq!(q.next(), Some(3));
    }
}
