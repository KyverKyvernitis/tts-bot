//! Queue races from voice.json (33ddc227). Writes change the authoritative
//! snapshot. A periodic observation need not arrive before admission or start.
use osaka_tts::queue::{GuildQueue, Snapshot};
use tts_policy::pending::Entry;

const A: u64 = 1;
const B: u64 = 2;
const C: u64 = 3;
const D: u64 = 4;

const ON: Snapshot = Snapshot {
    revision: 7,
    tts_revision: 7,
    enabled: true,
    last_disabled: 0,
};
const OFF: Snapshot = Snapshot {
    revision: 8,
    tts_revision: 8,
    enabled: false,
    last_disabled: 8,
};
const BACK_ON: Snapshot = Snapshot {
    revision: 9,
    tts_revision: 9,
    enabled: true,
    last_disabled: 8,
};

fn entry(token: u64, group: &str, signature: &str) -> Entry {
    Entry {
        token,
        group: group.into(),
        signature: signature.into(),
    }
}

fn playing_a() -> GuildQueue {
    let mut q = GuildQueue::new(3).unwrap();
    q.observe(ON).unwrap();
    let items = vec![
        entry(A, "a", "a"),
        entry(B, "b", "same"),
        entry(C, "c", "c"),
    ];
    assert!(q.admit(ON, items).unwrap().accepted);
    assert_eq!(q.reserve(), Some(A));
    assert!(q.prepared(A));
    assert!(q.try_start(ON, A).unwrap());
    assert_eq!(q.reserve(), Some(B));
    assert_eq!(q.pending(), vec![C]);
    q
}

#[test]
fn skip_8_late_completions_cannot_prepare_or_release_a_new_token() {
    for poll_before_admission in [true, false] {
        let mut q = playing_a();
        if poll_before_admission {
            q.observe(BACK_ON).unwrap();
        }
        let admission = q.admit(BACK_ON, vec![entry(D, "d", "same")]).unwrap();
        assert!(admission.accepted && !admission.deduplicated);
        assert_eq!(q.discarded(), &[B, C]);
        assert_eq!(q.next(), Some(D));
        // Also deliver both late completions with D already holding B's slot.
        if !poll_before_admission {
            assert_eq!(q.reserve(), Some(D));
        }
        for _ in 0..2 {
            assert!(!q.prepared(B));
        }
        q.observe(ON).unwrap();
        assert_eq!(q.snapshot().unwrap().revision, 9);
        assert_eq!(q.current(), Some(A));
        assert!(q.finish(A));
        assert!(!q.finish(A));
        assert_eq!(q.next(), Some(D));
        if poll_before_admission {
            assert_eq!(q.reserve(), Some(D));
        }
        assert!(!q.try_start(BACK_ON, D).unwrap());
        assert!(q.prepared(D));
        assert!(q.try_start(BACK_ON, D).unwrap());
        assert_eq!(q.current(), Some(D));
        assert_eq!(q.discarded(), &[B, C]);
    }
}

#[test]
fn enabled_alone_cannot_decide_the_first_frame() {
    // Minimal counterexample: one ready reservation, no other speech or poll.
    // Both histories end enabled at revision 9. Only one crossed a disable.
    let no_disable = Snapshot {
        last_disabled: 0,
        ..BACK_ON
    };
    for (latest, should_start) in [(no_disable, true), (BACK_ON, false)] {
        let mut q = GuildQueue::new(1).unwrap();
        q.observe(ON).unwrap();
        let admission = q.admit(ON, vec![entry(B, "b", "same")]).unwrap();
        assert!(admission.accepted);
        assert_eq!(q.reserve(), Some(B));
        assert!(q.prepared(B));
        assert!(latest.enabled);
        assert_eq!(q.try_start(latest, B).unwrap(), should_start);
        assert_eq!(q.current(), should_start.then_some(B));
        assert_eq!(q.discarded().contains(&B), !should_start);
    }
}

#[test]
fn cut_before_frame_and_frame_before_cut_at_the_same_millisecond() {
    enum Event {
        PrepareB,
        FinishA,
        Cut,
        FirstFrameB,
    }
    for (cut_seq, frame_seq) in [(3, 4), (4, 3)] {
        let mut q = playing_a();
        let mut latest = ON;
        let mut events = [
            (36_000, cut_seq, Event::Cut),
            (36_000, frame_seq, Event::FirstFrameB),
            (36_000, 2, Event::FinishA),
            (35_999, 1, Event::PrepareB),
        ];
        events.sort_by_key(|&(at_ms, seq, _)| (at_ms, seq));
        let frame_first = frame_seq < cut_seq;
        for (_, _, event) in events {
            match event {
                Event::PrepareB => assert!(q.prepared(B)),
                Event::FinishA => assert!(q.finish(A)),
                Event::Cut => latest = OFF,
                Event::FirstFrameB => assert_eq!(q.try_start(latest, B).unwrap(), frame_first),
            }
        }
        // If B already started, reconciling the cut must leave it playing.
        q.observe(latest).unwrap();
        assert_eq!(q.current(), frame_first.then_some(B));
        assert_eq!(q.finish(B), frame_first);
        assert!(!q.finish(B));
        let discarded: &[u64] = if frame_first { &[C] } else { &[B, C] };
        assert_eq!(q.discarded(), discarded);
        assert_eq!(q.next(), None);
    }
}

// #26: disable precedes both re-enable and the end of A. D enters after
// re-enable. All other placements, including clear before disable, are legal.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Step {
    Disable,
    Enable,
    AdmitD,
    FinishA,
    PrepareB,
    Poll,
    OldPoll,
    Clear,
}

#[derive(Debug, PartialEq, Eq)]
struct Trace {
    started: Vec<u64>,
    cancelled: Option<u64>,
    current: Option<u64>,
    discarded: Vec<u64>,
}

fn simulate(steps: &[Step], observe_writes: bool) -> Trace {
    use Step::*;
    let mut q = playing_a();
    let mut latest = ON;
    let mut started = vec![A];
    let mut cancelled = None;
    for &step in steps {
        match step {
            Disable => latest = OFF,
            Enable => latest = BACK_ON,
            AdmitD => assert!(
                q.admit(latest, vec![entry(D, "d", "same")])
                    .unwrap()
                    .accepted
            ),
            FinishA => {
                q.finish(A);
            }
            PrepareB => {
                q.prepared(B);
            }
            Poll => {
                q.observe(latest).unwrap();
            }
            OldPoll => {
                q.observe(ON).unwrap();
            }
            Clear => {
                cancelled = q.clear();
                if let Some(token) = cancelled {
                    assert!(q.confirm_cancel(token));
                }
            }
        }
        if observe_writes && matches!(step, Disable | Enable) {
            q.observe(latest).unwrap();
        }
        // C and D are ready as soon as they are reserved. B needs its callback.
        while q.current().is_none() {
            let Some(token) = q.reserved().or_else(|| q.reserve()) else {
                break;
            };
            if token != B {
                q.prepared(token);
            }
            if q.try_start(latest, token).unwrap() {
                started.push(token);
            } else if q.reserved() == Some(token) {
                break;
            }
        }
    }
    q.observe(latest).unwrap();
    assert_eq!(q.next(), None);
    Trace {
        started,
        cancelled,
        current: q.current(),
        discarded: q.discarded().to_vec(),
    }
}

fn compare_orders(steps: &mut [Step], pos: usize) -> usize {
    use Step::*;
    if pos < steps.len() {
        let mut count = 0;
        for i in pos..steps.len() {
            let prefix = &steps[..pos];
            if matches!(steps[i], Enable | FinishA) && !prefix.contains(&Disable)
                || steps[i] == AdmitD && !prefix.contains(&Enable)
            {
                continue;
            }
            steps.swap(i, pos);
            count += compare_orders(steps, pos + 1);
            steps.swap(i, pos);
        }
        return count;
    }
    let actual = simulate(steps, false);
    assert_eq!(actual, simulate(steps, true), "{steps:?}");
    // Independent oracle. A clear between admission and the end of A
    // discards D. A later clear cancels an already playing D instead.
    let index = |step| steps.iter().position(|&s| s == step);
    let clear = index(Clear);
    let clears_a = clear.is_some_and(|c| c < index(FinishA).unwrap());
    let removes_d = clear.is_some_and(|c| c > index(AdmitD).unwrap());
    let mut expected = Trace {
        started: vec![A],
        discarded: vec![B, C],
        current: (!removes_d).then_some(D),
        cancelled: if clears_a {
            Some(A)
        } else {
            removes_d.then_some(D)
        },
    };
    if clears_a && removes_d {
        expected.discarded.push(D);
    } else {
        expected.started.push(D);
    }
    assert_eq!(actual, expected, "{steps:?}");
    1
}

#[test]
fn delayed_observation_matches_immediate_cuts_in_all_v1_orders() {
    use Step::*;
    let mut steps = [
        Disable, Enable, AdmitD, FinishA, PrepareB, Poll, OldPoll, Clear,
    ];
    assert_eq!(compare_orders(&mut steps[..7], 0), 630);
    assert_eq!(compare_orders(&mut steps, 0), 5040);
}
