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
                // Re-saving "off" cannot move the cut. A new cut needs at
                // least one intervening revision to turn TTS back on.
                || (!old.enabled && self.last_disabled != old.last_disabled
                    && self.last_disabled == old.revision.saturating_add(1))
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

/// Position in one contiguous group admitted as a unit. Indexes start at 1.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Part {
    pub group: String,
    pub index: u32,
    pub total: u32,
}

struct Item {
    stamp: Stamp,
    part: Part,
    /// A later admission may reuse the group name, never the first token.
    first_token: u64,
    /// PendingQueue only exposes pop/put. Retain the key while pending so
    /// cancelling a specific group can preserve unrelated entries in order.
    pending_signature: Option<String>,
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

#[derive(Clone, Copy, PartialEq, Eq)]
enum Phase {
    Preparing,
    Ready,
    /// The executor was asked to consume a frame and may already have done so.
    AwaitingReceipt,
}

struct Reservation {
    token: u64,
    phase: Phase,
}

pub struct GuildQueue {
    capacity: usize,
    pending: Option<PendingQueue>,
    reservation: Option<Reservation>,
    current: Option<u64>,
    cancelling: bool,
    generation: u64,
    items: HashMap<u64, Item>,
    observed_revision: u64,
    invalid: bool,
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
            items: HashMap::new(),
            observed_revision: 0,
            invalid: false,
            applied: None,
            receipts: HashMap::new(),
            discarded: Vec::new(),
        })
    }

    /// The document reader can detect a missing field before a Snapshot exists.
    /// Fence even a contradictory read at the last accepted revision.
    pub fn invalidate(&mut self, revision: u64) {
        if revision >= self.observed_revision {
            self.observed_revision = revision;
            self.invalid = true;
        }
    }

    /// Apply at most once per TTS section revision, independently of other edits.
    pub fn observe(&mut self, state: Snapshot) -> Result<CutReceipt, String> {
        if state.revision < self.observed_revision {
            return self
                .receipt(state.tts_revision)
                .cloned()
                .ok_or_else(|| "unconfirmed stale snapshot".into());
        }
        self.invalidate(state.revision);
        state.validate(self.applied)?;
        self.invalid = false;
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
        // Only an explicit observation can correct an invalid read at the
        // same revision. Reusing a cached Snapshot is insufficient.
        if state.revision < self.observed_revision
            || (self.invalid && state.revision == self.observed_revision)
        {
            return Err("fresh TTS snapshot required".into());
        }
        if self.applied != Some(state) {
            self.observe(state)?;
        }
        Ok(state.enabled && !self.cancelling)
    }

    /// Detach a revoked reservation, but count only a proven discard. After
    /// invoking the consumer, the attempt owns reconciliation with the origin.
    /// A late result must never rewrite an already delivered cut receipt.
    fn revoke_if(&mut self, matches: impl FnOnce(&Self, u64) -> bool) -> Option<u64> {
        let r = self.reservation.as_ref()?;
        if !matches(self, r.token) {
            return None;
        }
        let discarded = (r.phase != Phase::AwaitingReceipt).then_some(r.token);
        self.reservation = None;
        discarded
    }

    /// A reservation is already outside PendingQueue. Release it first, then
    /// drain the invalid prefix. Stamps are monotonic because admission is fenced.
    fn discard_invalid(&mut self, cut: u64) {
        let generation = self.generation;
        let invalid =
            |stamp: Stamp| stamp.admission_revision < cut || stamp.queue_generation != generation;
        if let Some(token) = self.revoke_if(|q, t| invalid(q.items[&t].stamp)) {
            self.discarded.push(token);
        }
        if let Some(queue) = &mut self.pending {
            for token in queue.tokens() {
                let item = self.items.get_mut(&token).expect("admitted token");
                if !invalid(item.stamp) {
                    break;
                }
                let removed = queue.pop();
                debug_assert_eq!(removed, Some(token));
                item.pending_signature = None;
                self.discarded.push(token);
            }
        }
    }

    /// Delegate grouping, capacity and signature deduplication to tts-policy.
    /// A token, unlike a signature, cannot be recycled within this trace.
    pub fn admit(&mut self, state: Snapshot, mut entries: Vec<Entry>) -> Result<Admission, String> {
        if !self.reconcile(state)? || entries.is_empty() {
            return Ok(Admission::default());
        }
        if entries.iter().any(|e| self.items.contains_key(&e.token)) {
            return Err("token already admitted".into());
        }
        let stamp = Stamp {
            admission_revision: state.revision,
            queue_generation: self.generation,
        };
        let mut items = Vec::with_capacity(entries.len());
        for group in entries.chunk_by_mut(|a, b| a.group == b.group) {
            let first_token = group[0].token;
            let total = u32::try_from(group.len()).map_err(|_| "too many speech parts")?;
            for (i, entry) in group.iter_mut().enumerate() {
                // Give the native eviction policy the same occurrence identity
                // that the adapter uses for a reservation outside the queue.
                let group = std::mem::replace(&mut entry.group, first_token.to_string());
                items.push((
                    entry.token,
                    Item {
                        stamp,
                        part: Part {
                            group,
                            index: i as u32 + 1,
                            total,
                        },
                        first_token,
                        pending_signature: Some(entry.signature.clone()),
                    },
                ));
            }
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
        let mut admission = Admission {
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
            self.items.extend(items);
            // A reservation no longer counts toward capacity, but cannot play
            // as an orphan if the native policy evicted the rest of its group.
            if let Some(reserved) = self.revoke_if(|q, t| {
                admission
                    .evicted
                    .first()
                    .is_some_and(|&first| q.same_group(t, first))
            }) {
                admission.evicted.insert(0, reserved);
                admission.dropped_count += 1;
            }
            for token in &admission.evicted {
                self.items
                    .get_mut(token)
                    .expect("admitted token")
                    .pending_signature = None;
            }
            self.discarded.extend_from_slice(&admission.evicted);
        }
        Ok(admission)
    }

    pub fn reserve(&mut self) -> Option<u64> {
        if self.suspended() || self.reservation.is_some() {
            return None;
        }
        let token = self.pending.as_mut()?.pop()?;
        self.items
            .get_mut(&token)
            .expect("admitted token")
            .pending_signature = None;
        self.reservation = Some(Reservation {
            token,
            phase: Phase::Preparing,
        });
        Some(token)
    }

    fn transition(&mut self, token: u64, from: Phase, to: Phase) -> bool {
        if let Some(r) = &mut self.reservation {
            if r.token == token && r.phase == from {
                r.phase = to;
                return true;
            }
        }
        false
    }

    pub fn prepared(&mut self, token: u64) -> bool {
        self.transition(token, Phase::Preparing, Phase::Ready)
    }

    /// Enter only after a successful can_start, immediately before consumption.
    pub(super) fn await_receipt(&mut self, token: u64) -> bool {
        self.transition(token, Phase::Ready, Phase::AwaitingReceipt)
    }

    /// Requires proof of no frame. A cut or replacement leaves nothing to retry.
    pub(super) fn restore_after_non_start(&mut self, token: u64) -> bool {
        self.transition(token, Phase::AwaitingReceipt, Phase::Ready)
    }

    pub fn abort_reservation(&mut self, token: u64) -> bool {
        if !self
            .reservation
            .as_ref()
            .is_some_and(|r| r.token == token && r.phase != Phase::AwaitingReceipt)
        {
            return false;
        }
        self.discard_group(token);
        true
    }

    /// Drop only unstarted parts of this occurrence. The executor retains
    /// authority over any part already playing, including during cancellation.
    pub fn discard_group(&mut self, token: u64) {
        let Some(first) = self.items.get(&token).map(|item| item.first_token) else {
            return;
        };
        if let Some(t) = self.revoke_if(|q, t| q.same_group(t, first)) {
            self.discarded.push(t);
        }
        let Some(queue) = &mut self.pending else {
            return;
        };
        let tokens = queue.tokens();
        if !tokens.iter().any(|t| self.items[t].first_token == first) {
            return;
        }
        // Rotate once through the original entries. Native pop/put updates
        // signature counts, even if two unrelated parts share a signature.
        for t in tokens {
            let removed = queue.pop();
            debug_assert_eq!(removed, Some(t));
            let item = self.items.get_mut(&t).expect("admitted token");
            if item.first_token == first {
                item.pending_signature = None;
                self.discarded.push(t);
            } else {
                queue
                    .put(Entry {
                        token: t,
                        group: item.first_token.to_string(),
                        signature: item.pending_signature.clone().expect("pending signature"),
                    })
                    .expect("restoring a popped entry cannot exceed capacity");
            }
        }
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
                .is_some_and(|r| r.token == token && r.phase == Phase::Ready))
    }

    /// The first consumed frame, not the completion of synthesis, starts speech.
    pub fn try_start(&mut self, state: Snapshot, token: u64) -> Result<bool, String> {
        if !self.can_start(state, token)? {
            return Ok(false);
        }
        self.commit_start(token);
        Ok(true)
    }

    /// Only after can_start, under the same exclusive access.
    pub(super) fn commit_start(&mut self, token: u64) {
        debug_assert_eq!(self.reserved(), Some(token));
        self.reservation = None;
        self.current = Some(token);
    }

    pub fn finish(&mut self, token: u64) -> bool {
        !self.cancelling && self.settle_current(token)
    }

    /// For the comparator after verifying a terminal receipt from the origin.
    pub(crate) fn settle_current(&mut self, token: u64) -> bool {
        if self.current != Some(token) {
            return false;
        }
        self.cancelling = false;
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
        self.cancelling && self.settle_current(token)
    }

    pub fn suspended(&self) -> bool {
        self.cancelling || self.invalid || self.applied.is_none()
    }

    pub fn snapshot(&self) -> Option<Snapshot> {
        self.applied
    }

    pub fn receipt(&self, tts_revision: u64) -> Option<&CutReceipt> {
        self.receipts.get(&tts_revision)
    }

    pub fn stamp(&self, token: u64) -> Option<Stamp> {
        self.items.get(&token).map(|item| item.stamp)
    }

    pub fn part(&self, token: u64) -> Option<&Part> {
        self.items.get(&token).map(|item| &item.part)
    }

    pub fn same_group(&self, a: u64, b: u64) -> bool {
        self.items
            .get(&a)
            .zip(self.items.get(&b))
            .is_some_and(|(a, b)| a.first_token == b.first_token)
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

    fn ready_pair() -> GuildQueue {
        let mut q = GuildQueue::new(2).unwrap();
        q.admit(ON, vec![item(2, "f1"), item(3, "f1")]).unwrap();
        assert_eq!(q.reserve(), Some(2));
        assert!(!q.await_receipt(2));
        assert!(q.prepared(2));
        q
    }

    #[test]
    fn a_cut_counts_only_proven_discards_even_on_replay() {
        let back = Snapshot {
            revision: 9,
            tts_revision: 9,
            last_disabled: 8,
            ..ON
        };
        for attempted in [false, true] {
            let mut q = ready_pair();
            if attempted {
                assert!(q.await_receipt(2));
            }
            let receipt = q.observe(back).unwrap();
            assert_eq!(
                receipt.discarded,
                if attempted { vec![3] } else { vec![2, 3] }
            );
            assert!(q.admit(back, vec![item(4, "f1")]).unwrap().accepted);
            assert_eq!(q.reserve(), Some(4));
            assert!(q.prepared(4));
            assert!(!q.restore_after_non_start(2));
            assert!(!q.release_reservation(2));
            q.discard_group(2);
            assert_eq!(q.observe(back).unwrap(), receipt);
            assert_eq!(q.discarded(), receipt.discarded);
            assert_eq!(q.reserved(), Some(4));
        }
    }

    #[test]
    fn clear_cancel_and_eviction_do_not_charge_an_uncertain_frame() {
        let mut q = ready_pair();
        assert!(q.await_receipt(2));
        assert_eq!(q.clear(), None);
        assert_eq!(q.discarded(), &[3]);
        assert_eq!(q.reserved(), None);
        assert!(!q.restore_after_non_start(2));

        let mut q = ready_pair();
        assert!(q.await_receipt(2));
        q.admit(ON, vec![item(4, "d")]).unwrap();
        q.discard_group(2);
        assert_eq!(q.discarded(), &[3]);
        assert_eq!(q.reserved(), None);
        assert_eq!(q.pending(), [4]);

        let mut q = ready_pair();
        assert!(q.await_receipt(2));
        let added = q.admit(ON, vec![item(4, "d"), item(5, "d")]).unwrap();
        assert_eq!(added.evicted, [3]);
        assert_eq!(added.dropped_count, 1);
        assert_eq!(q.discarded(), &[3]);
        assert_eq!(q.reserved(), None);
        assert_eq!(q.pending(), [4, 5]);
    }

    #[test]
    fn eviction_of_another_group_preserves_the_uncertain_reservation() {
        let mut q = GuildQueue::new(2).unwrap();
        q.admit(ON, vec![item(2, "b"), item(3, "c")]).unwrap();
        assert_eq!(q.reserve(), Some(2));
        assert!(q.prepared(2));
        assert!(q.await_receipt(2));
        let added = q.admit(ON, vec![item(4, "d"), item(5, "d")]).unwrap();
        assert_eq!(added.evicted, [3]);
        assert_eq!(q.discarded(), &[3]);
        assert_eq!(q.reserved(), Some(2));
        assert!(q.restore_after_non_start(2));
        assert!(q.try_start(ON, 2).unwrap());
        assert_eq!(q.pending(), [4, 5]);
    }

    #[test]
    fn only_proof_of_non_start_can_rearm_an_uncertain_reservation() {
        let mut q = ready_pair();
        assert!(!q.await_receipt(3));
        assert!(q.await_receipt(2));
        assert!(!q.await_receipt(2));
        assert!(!q.prepared(2));
        assert!(!q.abort_reservation(2));
        assert!(!q.try_start(ON, 2).unwrap());
        assert!(!q.restore_after_non_start(3));
        assert!(q.restore_after_non_start(2));
        assert!(!q.restore_after_non_start(2));
        assert!(q.can_start(ON, 2).unwrap());
        assert!(q.await_receipt(2));
        q.commit_start(2);
        assert_eq!(q.current(), Some(2));
        assert_eq!(q.pending(), [3]);
        assert!(q.discarded().is_empty());
    }

    #[test]
    fn terminal_receipt_releases_only_the_matching_reservation_once() {
        let mut q = ready_pair();
        assert!(q.await_receipt(2));
        assert!(!q.release_reservation(3));
        assert!(q.release_reservation(2));
        assert_eq!(q.reserve(), Some(3));
        assert!(!q.release_reservation(2));
        assert_eq!(q.reserved(), Some(3));
        assert!(q.discarded().is_empty());
    }

    #[test]
    fn gtts_parts_reconstruct_the_request_once_in_order() {
        let text = (0..=240)
            .map(|n| format!("t{n:03}"))
            .collect::<Vec<_>>()
            .join(" ");
        let pieces = tts_policy::split_text(&text, false, 420, 3);
        assert_eq!(text.len(), 1204);
        assert_eq!(
            pieces.iter().map(String::len).collect::<Vec<_>>(),
            [419, 419, 364]
        );
        let mut q = GuildQueue::new(3).unwrap();
        let entries = (1..=3).map(|t| item(t, "f1")).collect();
        assert!(q.admit(ON, entries).unwrap().accepted);
        let mut consumed = Vec::new();
        while let Some(token) = q.reserve() {
            let part = q.part(token).unwrap();
            assert_eq!(part.group, "f1");
            assert_eq!(part.total, 3);
            assert_eq!(u64::from(part.index), token);
            consumed.push(pieces[part.index as usize - 1].as_str());
            assert!(q.prepared(token));
            assert!(q.try_start(ON, token).unwrap());
            assert!(q.finish(token));
            assert!(!q.try_start(ON, token).unwrap());
        }
        assert_eq!(consumed.join(" "), text);
    }

    #[test]
    fn eviction_of_the_tail_prevents_an_orphan_first_frame() {
        let mut q = GuildQueue::new(3).unwrap();
        q.admit(ON, (1..=3).map(|t| item(t, "a")).collect())
            .unwrap();
        assert_eq!(q.reserve(), Some(1));
        assert!(q.prepared(1));
        let added = q.admit(ON, vec![item(4, "d"), item(5, "d")]).unwrap();
        assert_eq!(added.evicted, [1, 2, 3]);
        assert_eq!(added.dropped_count, 3);
        assert!(!q.try_start(ON, 1).unwrap());
        assert!(!q.abort_reservation(1));
        assert_eq!(q.discarded(), &[1, 2, 3]);
        assert_eq!(q.pending(), [4, 5]);
    }

    #[test]
    fn failure_or_cancellation_in_the_middle_cannot_release_a_new_occurrence() {
        for preparation_failed in [true, false] {
            let mut q = GuildQueue::new(4).unwrap();
            q.admit(ON, (1..=3).map(|t| item(t, "f1")).collect())
                .unwrap();
            assert_eq!(q.reserve(), Some(1));
            assert!(q.prepared(1));
            assert!(q.try_start(ON, 1).unwrap());
            assert_eq!(q.reserve(), Some(2));
            q.admit(ON, vec![item(4, "f2"), item(5, "f1")]).unwrap();
            assert!(q.same_group(1, 3));
            assert!(!q.same_group(1, 5));
            if preparation_failed {
                assert!(q.abort_reservation(2));
            } else {
                q.discard_group(1);
            }
            assert_eq!(q.current(), Some(1));
            assert!(q.finish(1));
            assert_eq!(q.reserve(), Some(4));
            q.discard_group(1);
            assert!(!q.abort_reservation(2));
            assert!(!q.prepared(2));
            assert_eq!(q.discarded(), &[2, 3]);
            assert_eq!(q.reserved(), Some(4));
            assert_eq!(q.pending(), [5]);
        }
    }

    #[test]
    fn dropping_an_interior_group_preserves_order_and_signature_counts() {
        let mut q = GuildQueue::new(4).unwrap();
        let duplicate = |token| Entry {
            signature: "1".into(),
            ..item(token, "b")
        };
        q.admit(
            ON,
            vec![item(1, "a"), duplicate(2), item(3, "b"), item(4, "c")],
        )
        .unwrap();
        q.discard_group(3);
        assert_eq!(q.pending(), [1, 4]);
        assert_eq!(q.discarded(), &[2, 3]);
        assert!(q.admit(ON, vec![duplicate(5)]).unwrap().deduplicated);
        assert_eq!(q.reserve(), Some(1));
        assert!(q.admit(ON, vec![duplicate(5)]).unwrap().accepted);
        assert_eq!(q.pending(), [4, 5]);
    }

    #[test]
    fn contradictory_read_needs_an_explicit_correction_even_at_revision_zero() {
        for revision in [0, 7] {
            let state = Snapshot {
                revision,
                tts_revision: 0,
                ..ON
            };
            let mut q = GuildQueue::new(2).unwrap();
            q.admit(state, vec![item(1, "a")]).unwrap();
            assert!(q
                .observe(Snapshot {
                    enabled: false,
                    ..state
                })
                .is_err());
            assert!(q.suspended());
            assert_eq!(q.reserve(), None);
            assert!(q.admit(state, vec![item(2, "b")]).is_err());
            assert_eq!(q.observe(state).unwrap().tts_revision, 0);
            assert_eq!(q.reserve(), Some(1));
            assert!(q.prepared(1));
            q.invalidate(revision);
            assert!(q.try_start(state, 1).is_err());
            q.observe(state).unwrap();
            assert!(q.try_start(state, 1).unwrap());
        }
    }

    #[test]
    fn repeated_disable_preserves_the_original_cut() {
        let mut q = GuildQueue::new(2).unwrap();
        q.admit(ON, vec![item(1, "a"), item(2, "b")]).unwrap();
        let off = Snapshot {
            revision: 8,
            tts_revision: 8,
            enabled: false,
            last_disabled: 8,
        };
        let receipt = q.observe(off).unwrap();
        let again = Snapshot {
            revision: 9,
            tts_revision: 9,
            ..off
        };
        assert!(q
            .observe(Snapshot {
                last_disabled: 9,
                ..again
            })
            .is_err());
        assert!(q.suspended());
        assert!(q.receipt(9).is_none());
        assert!(q.observe(again).unwrap().discarded.is_empty());
        assert_eq!(q.observe(off).unwrap(), receipt);
        assert_eq!(receipt.discarded, [1, 2]);
        assert_eq!(q.discarded(), &[1, 2]);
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
