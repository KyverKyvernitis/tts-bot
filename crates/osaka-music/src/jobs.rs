//! Offline reservation model for a single phone job. Times are controller
//! milliseconds. Lease identifiers in this model are synthetic, never secrets.
//! A successful update job confirms delivery. Activation is a separate check.

use crate::compatibility::{check_task, Refusal, Transport};
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Reservation {
    pub job_id: String,
    pub worker_id: String,
    pub attempt: u32,
    pub lease_id: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum Peer {
    Offline,
    Legacy,
    Correlated,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum Status {
    Succeeded,
    Failed,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Report {
    Progress,
    Result(Status),
    Heartbeat(Status),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Decision {
    Renewed,
    Recorded(Status),
    Replay(Status),
    Reconcile,
    Stale,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ReserveError {
    Unsupported(Refusal),
    Invalid,
    Offline,
    Busy,
    Reconcile,
    Finished,
    Exhausted,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
enum State {
    Running,
    NoEffect,
    Finished(Status),
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
struct Attempt {
    key: Reservation,
    peer: Peer,
    expires_ms: u64,
    state: State,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Job {
    job_id: String,
    lease_ms: u64,
    max_attempts: u32,
    current: Option<Attempt>,
}

impl Job {
    pub fn new(
        job_id: &str,
        task: &str,
        lease_seconds: u32,
        max_attempts: u32,
    ) -> Result<Self, ReserveError> {
        check_task(Transport::Queue, task).map_err(ReserveError::Unsupported)?;
        if job_id.trim().is_empty() {
            return Err(ReserveError::Invalid);
        }
        Ok(Self {
            job_id: job_id.into(),
            lease_ms: u64::from(lease_seconds.clamp(10, 7200)) * 1000,
            max_attempts: max_attempts.clamp(1, 5),
            current: None,
        })
    }

    pub fn reserve(
        &mut self,
        worker_id: &str,
        peer: Peer,
        lease_id: &str,
        now_ms: u64,
    ) -> Result<Reservation, ReserveError> {
        if peer == Peer::Offline {
            return Err(ReserveError::Offline);
        }
        if worker_id.trim().is_empty() || lease_id.trim().is_empty() {
            return Err(ReserveError::Invalid);
        }
        let attempt = match &self.current {
            None => 1,
            Some(last) => {
                match last.state {
                    State::Finished(_) => return Err(ReserveError::Finished),
                    State::Running if now_ms < last.expires_ms => return Err(ReserveError::Busy),
                    State::Running if last.peer == Peer::Legacy || peer == Peer::Legacy => {
                        return Err(ReserveError::Reconcile);
                    }
                    _ => {}
                }
                if last.key.attempt >= self.max_attempts {
                    return Err(ReserveError::Exhausted);
                }
                if lease_id == last.key.lease_id {
                    return Err(ReserveError::Invalid);
                }
                last.key.attempt + 1
            }
        };
        let key = Reservation {
            job_id: self.job_id.clone(),
            worker_id: worker_id.into(),
            attempt,
            lease_id: lease_id.into(),
        };
        self.current = Some(Attempt {
            key: key.clone(),
            peer,
            expires_ms: now_ms.saturating_add(self.lease_ms),
            state: State::Running,
        });
        Ok(key)
    }

    /// An untagged report is unambiguous only during the single initial
    /// reservation of a legacy worker. A timestamp cannot identify a retry.
    pub fn observe_legacy(
        &mut self,
        job_id: &str,
        worker_id: &str,
        report: Report,
        now_ms: u64,
    ) -> Decision {
        let Some(active) = &self.current else {
            return Decision::Stale;
        };
        if active.peer != Peer::Legacy
            || active.key.job_id != job_id
            || active.key.worker_id != worker_id
        {
            return Decision::Stale;
        }
        if active.key.attempt != 1 || now_ms >= active.expires_ms {
            return Decision::Reconcile;
        }
        self.observe(&active.key.clone(), report, now_ms)
    }

    /// Both result channels obey exactly the same ownership and expiry checks.
    pub fn observe(&mut self, key: &Reservation, report: Report, now_ms: u64) -> Decision {
        let Some(active) = &mut self.current else {
            return Decision::Stale;
        };
        if &active.key != key {
            return Decision::Stale;
        }
        if let State::Finished(status) = active.state {
            return match report {
                Report::Progress => Decision::Stale,
                _ => Decision::Replay(status),
            };
        }
        if active.state != State::Running || now_ms >= active.expires_ms {
            return Decision::Stale;
        }
        match report {
            Report::Progress => {
                active.expires_ms = active.expires_ms.max(now_ms.saturating_add(self.lease_ms));
                Decision::Renewed
            }
            Report::Result(status) | Report::Heartbeat(status) => {
                active.state = State::Finished(status);
                Decision::Recorded(status)
            }
        }
    }

    /// Independent evidence from the original executor, never inferred from
    /// timeout or a missing receipt. Legacy retries require proof of no effect.
    pub fn reconcile(&mut self, key: &Reservation, proof: Proof) -> bool {
        let Some(active) = &mut self.current else {
            return false;
        };
        if &active.key != key || active.state != State::Running {
            return false;
        }
        active.state = match proof {
            Proof::NoEffect => State::NoEffect,
            Proof::Finished(status) => State::Finished(status),
        };
        true
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Proof {
    NoEffect,
    Finished(Status),
}
