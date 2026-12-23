use osaka_music::compatibility::Refusal;
use osaka_music::jobs::{Decision, Job, Peer, Proof, Report, Reservation, ReserveError, Status};

fn restored(job: &Job) -> Job {
    serde_json::from_slice(&serde_json::to_vec(job).unwrap()).unwrap()
}

const FINAL: Report = Report::Result(Status::Succeeded);
const HEARTBEAT: Report = Report::Heartbeat(Status::Succeeded);

#[test]
fn reject_before_reserving_an_unsupported_or_offline_task() {
    assert_eq!(
        Job::new("J", "tts_agent_synthesize", 240, 2),
        Err(ReserveError::Unsupported(Refusal::MissingJobHandler))
    );
    let mut job = Job::new("J", "ping", 240, 2).unwrap();
    assert_eq!(
        job.reserve("w1", Peer::Offline, "L1", 0),
        Err(ReserveError::Offline)
    );
    assert_eq!(
        job.reserve("w1", Peer::Correlated, "L1", 1)
            .unwrap()
            .attempt,
        1
    );
}

#[test]
fn late_result_progress_or_heartbeat_cannot_consume_attempt_two() {
    for worker in ["w1", "w2"] {
        let mut job = Job::new("J", "ping", 240, 2).unwrap();
        let first = job.reserve("w1", Peer::Correlated, "L1", 0).unwrap();
        assert_eq!(
            job.observe(&first, Report::Progress, 100_000),
            Decision::Renewed
        );
        let mut job = restored(&job);
        assert_eq!(
            job.reserve(worker, Peer::Correlated, "L2", 339_999),
            Err(ReserveError::Busy)
        );
        assert_eq!(job.observe(&first, FINAL, 340_000), Decision::Stale);
        assert_eq!(
            job.reserve(worker, Peer::Legacy, "L2", 340_000),
            Err(ReserveError::Reconcile)
        );
        let second = job
            .reserve(worker, Peer::Correlated, "L2", 340_000)
            .unwrap();
        assert_eq!(second.attempt, 2);
        let expected = job.clone();
        for report in [Report::Progress, FINAL, HEARTBEAT] {
            for key in [
                first.clone(),
                Reservation {
                    job_id: "K".into(),
                    ..second.clone()
                },
                Reservation {
                    worker_id: "w3".into(),
                    ..second.clone()
                },
                Reservation {
                    attempt: 1,
                    ..second.clone()
                },
                Reservation {
                    lease_id: "L1".into(),
                    ..second.clone()
                },
            ] {
                assert_eq!(job.observe(&key, report, 340_001), Decision::Stale);
            }
            assert_eq!(
                job.observe_legacy("J", worker, report, 340_001),
                Decision::Stale
            );
            assert_eq!(job, expected);
        }
        assert!(!job.reconcile(&first, Proof::NoEffect));
        assert_eq!(
            job.observe(&second, HEARTBEAT, 340_002),
            Decision::Recorded(Status::Succeeded)
        );
        // A pending POST may survive a restart after heartbeat reconciliation.
        let mut job = restored(&job);
        assert_eq!(
            job.observe(&second, FINAL, 340_003),
            Decision::Replay(Status::Succeeded)
        );
        assert_eq!(job.observe(&first, FINAL, 340_004), Decision::Stale);
        assert_eq!(
            job.reserve("w2", Peer::Correlated, "L3", 600_000),
            Err(ReserveError::Finished)
        );
    }
}

#[test]
fn expiry_cannot_renew_a_lease_or_exceed_the_retry_limit() {
    let mut job = Job::new("J", "ping", 10, 1).unwrap();
    let first = job.reserve("w1", Peer::Correlated, "L1", 0).unwrap();
    assert_eq!(
        job.observe(&first, Report::Progress, 10_000),
        Decision::Stale
    );
    assert_eq!(job.observe(&first, HEARTBEAT, 10_001), Decision::Stale);
    assert_eq!(
        job.reserve("w1", Peer::Correlated, "L2", 10_002),
        Err(ReserveError::Exhausted)
    );
}

#[test]
fn legacy_delivery_within_the_first_lease_returns_the_original_result() {
    let mut job = Job::new("J", "worker_update", 240, 2).unwrap();
    job.reserve("w1", Peer::Legacy, "L1", 0).unwrap();
    assert_eq!(
        job.observe_legacy("J", "w2", HEARTBEAT, 100),
        Decision::Stale
    );
    assert_eq!(
        job.observe_legacy("J", "w1", Report::Result(Status::Failed), 101),
        Decision::Recorded(Status::Failed)
    );
    assert_eq!(
        job.observe_legacy("J", "w1", HEARTBEAT, 102),
        Decision::Replay(Status::Failed)
    );
}

#[test]
fn ambiguous_legacy_update_requires_proof_before_redistribution() {
    let mut job = Job::new("J", "worker_update", 240, 2).unwrap();
    let old = job.reserve("w1", Peer::Legacy, "L1", 0).unwrap();
    let mut job = restored(&job);
    assert_eq!(
        job.observe_legacy("J", "w1", HEARTBEAT, 240_000),
        Decision::Reconcile
    );
    assert_eq!(
        job.reserve("w2", Peer::Correlated, "L2", 240_001),
        Err(ReserveError::Reconcile)
    );

    let mut finished = job.clone();
    assert!(finished.reconcile(&old, Proof::Finished(Status::Succeeded)));
    assert_eq!(
        finished.reserve("w1", Peer::Legacy, "L2", 240_002),
        Err(ReserveError::Finished)
    );

    assert!(job.reconcile(&old, Proof::NoEffect));
    let retry = job.reserve("w1", Peer::Legacy, "L2", 240_002).unwrap();
    for report in [Report::Progress, FINAL, HEARTBEAT] {
        assert_eq!(
            job.observe_legacy("J", "w1", report, 240_003),
            Decision::Reconcile
        );
    }
    assert!(!job.reconcile(&old, Proof::Finished(Status::Succeeded)));
    assert!(job.reconcile(&retry, Proof::Finished(Status::Failed)));
}
