use osaka_music::history::{History, Track};
use serde_json::{from_value, json, to_value};

fn pair(same_url: bool) -> (Track, Track) {
    let mut a = Track::new("a", "https://example.test/a", 123456789012345678);
    let mut b = Track::new("b", "https://example.test/b", 123456789012345679);
    if same_url {
        b.url = a.url.clone();
    }
    a.metadata.insert("requester_name".into(), json!("Ana"));
    a.metadata.insert(
        "archive_ref".into(),
        json!({"message_id": 123456789012345680_u64}),
    );
    b.metadata.insert("requester_name".into(), json!("Bia"));
    b.metadata.insert(
        "archive_segments".into(),
        json!([{"index": 0}, {"index": 1}]),
    );
    (a, b)
}

fn assert_state(history: &History, current: Option<&Track>, queued: &[&Track], played: &[&Track]) {
    assert_eq!(history.current(), current);
    assert!(history.queue().iter().eq(queued.iter().copied()));
    assert!(history.played().iter().eq(played.iter().copied()));
    assert_eq!(history.history_size(), played.len());
    assert_eq!(history.previous_available(), !played.is_empty());
}

fn advance(history: &mut History, skip: bool) {
    let token = history.playback_token();
    if skip {
        assert!(history.skip());
    } else {
        assert!(history.finish(token));
    }
    let after = history.clone();
    assert!(!history.finish(token));
    assert_eq!(*history, after);
}

#[test]
fn previous_during_b_or_after_both_tracks_keeps_each_occurrence() {
    for same_url in [false, true] {
        let (a, b) = pair(same_url);
        for skip_a in [false, true] {
            let mut history = History::default();
            assert!(history.enqueue(a.clone()));
            assert!(history.enqueue(b.clone()));
            assert_state(&history, Some(&a), &[&b], &[]);
            let first_a = history.playback_token();
            advance(&mut history, skip_a);
            assert_state(&history, Some(&b), &[], &[&a]);

            for end_b in [None, Some(false), Some(true)] {
                let mut branch = history.clone();
                if let Some(skip_b) = end_b {
                    advance(&mut branch, skip_b);
                    assert_state(&branch, None, &[], &[&a, &b]);
                    assert!(branch.previous());
                    assert_state(&branch, Some(&b), &[], &[&a]);
                }
                assert!(branch.previous());
                assert_state(&branch, Some(&a), &[&b], &[]);
                let restored = branch.clone();
                assert!(!branch.previous());
                assert!(!branch.finish(first_a));
                assert_eq!(branch, restored);
            }
        }
    }
}

#[test]
fn previous_rewinds_the_interrupted_track_and_preserves_the_tail() {
    let (a, mut b) = pair(true);
    b.metadata.insert("start_offset_seconds".into(), json!(12));
    let tail = Track::new("c", "https://example.test/c", 17);
    let mut history = History::default();
    for track in [&a, &b, &tail] {
        assert!(history.enqueue(track.clone()));
    }
    assert!(history.skip());
    let token = history.playback_token();
    assert!(history.update_playback(token, 25_000, true));
    assert!(history.previous());
    assert!(!history.update_playback(token, 26_000, true));
    assert_eq!(history.position_ms(), 0);
    assert!(!history.paused());
    b.metadata.insert("start_offset_seconds".into(), json!(0));
    assert_state(&history, Some(&a), &[&b, &tail], &[]);
    assert!(history.skip());
    assert_state(&history, Some(&b), &[&tail], &[&a]);
}

#[test]
fn invalid_or_repeated_occurrence_cannot_shadow_another_requester() {
    let (a, mut b) = pair(true);
    let mut history = History::default();
    assert!(!history.enqueue(Track::new(" ", "https://example.test/a", 1)));
    let mut shadow = b.clone();
    shadow.metadata.insert("queue_item_id".into(), json!("a"));
    assert!(!history.enqueue(shadow));
    assert!(history.enqueue(a.clone()));
    b.queue_item_id = a.queue_item_id.clone();
    assert!(!history.enqueue(b.clone()));
    assert!(history.skip());
    assert!(!history.enqueue(b));
    assert_state(&history, None, &[], &[&a]);
    let payload = to_value(&a).unwrap();
    assert_eq!(payload["requester_id"].as_u64(), Some(123456789012345678));
    assert_eq!(
        payload["archive_ref"]["message_id"].as_u64(),
        Some(123456789012345680)
    );
    assert_eq!(from_value::<Track>(payload).unwrap(), a);
}

#[test]
fn bounded_history_evicts_oldest_first() {
    let mut history = History::default();
    for i in 0..27 {
        assert!(history.enqueue(Track::new(i.to_string(), "https://example.test/a", 1)));
        assert!(history.skip());
    }
    assert_eq!(history.history_size(), 25);
    assert_eq!(history.played().front().unwrap().queue_item_id, "2");
    assert_eq!(history.played().back().unwrap().queue_item_id, "26");
}
