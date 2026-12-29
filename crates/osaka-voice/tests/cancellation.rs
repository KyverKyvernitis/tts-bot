//! #46. A confirmação pertence à reprodução original, inclusive após
//! liberar a fila e voltar a usar o mesmo token em outra instância.
use osaka_store::{Error, GuildId};
use osaka_voice::{CancelError, Play, Playback, Reservation, Session, Terminal, VoiceConsumer};
use serde_json::json;
use tts_policy::pending::Entry;

fn setup() -> (VoiceConsumer, GuildId) {
    let id = "411".parse().unwrap();
    let mut voice = VoiceConsumer::new(4).unwrap();
    voice
        .observe_records(
            id,
            [json!({
                "guild_id":id, "dashboard_revision":7, "dashboard_section_revisions":{"tts":7},
                "tts_enabled":true, "tts_last_disabled_revision":0
            })],
        )
        .unwrap();
    (voice, id)
}

fn entry(token: u64) -> Entry {
    Entry {
        token,
        group: token.to_string(),
        signature: token.to_string(),
    }
}

fn ready(voice: &mut VoiceConsumer, id: GuildId) -> Reservation {
    let r = voice.reserve(id).unwrap();
    assert!(voice.prepared(&r));
    r
}

fn target(guild_id: GuildId) -> Playback {
    Playback {
        guild_id,
        session: Session {
            bot_id: 17,
            worker_id: "w1".into(),
            generation: 0,
        },
        play: Play {
            token: 1,
            tts_request_id: "f1".into(),
            command_id: "c1".into(),
        },
    }
}

#[test]
fn ack_and_finish_cannot_replace_a_terminal_from_the_origin() {
    for terminal in [Terminal::Cancelled, Terminal::Completed, Terminal::Partial] {
        let (mut voice, id) = setup();
        voice.admit(id, vec![entry(1), entry(2), entry(3)]).unwrap();
        let a = ready(&mut voice, id);
        let origin = target(id);
        assert_eq!(voice.try_start_on(&a, origin.clone()), Ok(true));
        let b = ready(&mut voice, id);
        let (first, changed) = voice.clear(id, "c2").unwrap();
        assert!(changed && !first.acknowledged && !first.confirmed);
        assert_eq!(first.outcome, None);
        assert_eq!(first.discarded, [2, 3]);
        assert_eq!(first.target.as_ref(), Some(&origin));
        assert_eq!(first.generation, 1);
        assert_eq!(voice.clear(id, "c2"), Ok((first, false)));
        assert_eq!(voice.clear(id, "c3"), Err(CancelError::CancelPending));
        let (ack, changed) = voice.ack_cancel(id, "c2", &origin).unwrap();
        assert!(changed && ack.acknowledged && !ack.confirmed);
        assert_eq!(voice.ack_cancel(id, "c2", &origin), Ok((ack, false)));
        assert!(!voice.finish(&a));
        assert_eq!(voice.try_start(&b), Ok(false));
        assert!(!voice.admit(id, vec![entry(4)]).unwrap().accepted);
        assert!(!voice.release_idle(id));
        assert_eq!(voice.queue(id).unwrap().current(), Some(1));

        let (done, changed) = voice.confirm_cancel(id, "c2", &origin, terminal).unwrap();
        assert!(changed && done.acknowledged && done.confirmed);
        assert_eq!(done.outcome, Some(terminal));
        assert_eq!(voice.queue(id).unwrap().discarded(), [2, 3]);
        assert!(voice.release_idle(id));
        voice.admit(id, vec![entry(1)]).unwrap();
        let next = ready(&mut voice, id);
        let mut fresh = target(id);
        fresh.play.command_id = "c4".into();
        fresh.play.tts_request_id = "f2".into();
        assert_eq!(voice.try_start_on(&a, fresh.clone()), Ok(false));
        assert_eq!(
            voice.try_start_on(&next, origin.clone()),
            Err(Error::Conflict)
        );
        assert_eq!(voice.try_start_on(&next, fresh.clone()), Ok(true));
        assert_eq!(voice.clear(id, "c2"), Ok((done.clone(), false)));
        assert_eq!(voice.clear(id, "c3"), Err(CancelError::CancelPending));
        assert_eq!(voice.queue(id).unwrap().generation(), 0);
        assert_eq!(voice.clear(id, "c5").unwrap().0.target, Some(fresh.clone()));
        assert_eq!(
            voice.confirm_cancel(id, "c2", &origin, terminal),
            Ok((done.clone(), false))
        );
        assert_eq!(voice.ack_cancel(id, "c2", &origin), Ok((done, false)));
        assert_eq!(
            voice.confirm_cancel(id, "c5", &origin, terminal),
            Err(CancelError::TargetMismatch)
        );
        assert_eq!(voice.queue(id).unwrap().current(), Some(1));
        assert!(
            voice
                .confirm_cancel(id, "c5", &fresh, Terminal::Completed)
                .unwrap()
                .1
        );
        assert_eq!(
            voice.confirm_cancel(id, "c5", &fresh, Terminal::Partial),
            Err(CancelError::Conflict)
        );
    }
}

#[test]
fn matching_commands_and_tokens_still_require_the_exact_guild_and_executor() {
    let (mut voice, id) = setup();
    let other = "422".parse().unwrap();
    voice
        .observe_records(other, [json!({"guild_id":other})])
        .unwrap();
    for guild in [id, other] {
        voice.admit(guild, vec![entry(1)]).unwrap();
        let a = ready(&mut voice, guild);
        assert_eq!(voice.try_start_on(&a, target(guild)), Ok(true));
        voice.clear(guild, "c2").unwrap();
    }
    for field in 0..7 {
        let mut wrong = target(id);
        match field {
            0 => wrong.guild_id = other,
            1 => wrong.session.bot_id += 1,
            2 => wrong.session.worker_id.push('x'),
            3 => wrong.session.generation += 1,
            4 => wrong.play.token += 1,
            5 => wrong.play.tts_request_id.push('x'),
            _ => wrong.play.command_id.push('x'),
        }
        assert_eq!(
            voice.ack_cancel(id, "c2", &wrong),
            Err(CancelError::TargetMismatch)
        );
        assert_eq!(
            voice.confirm_cancel(id, "c2", &wrong, Terminal::Cancelled),
            Err(CancelError::TargetMismatch)
        );
    }
    assert!(!voice.clear(id, "c2").unwrap().0.acknowledged);
    assert!(
        voice
            .confirm_cancel(id, "c2", &target(id), Terminal::Cancelled)
            .unwrap()
            .1
    );
    assert_eq!(voice.queue(other).unwrap().current(), Some(1));
    assert!(voice.queue(other).unwrap().suspended());
}

#[test]
fn rejected_identifiers_do_not_consume_the_reservation_or_clear_the_queue() {
    let (mut voice, id) = setup();
    voice.admit(id, vec![entry(1)]).unwrap();
    let a = ready(&mut voice, id);
    for field in 0..6 {
        let mut bad = target(id);
        match field {
            0 => bad.guild_id = "422".parse().unwrap(),
            1 => bad.session.bot_id = 0,
            2 => bad.session.worker_id = "w 1".into(),
            3 => bad.play.token = 2,
            4 => bad.play.tts_request_id = "🎧".repeat(81),
            _ => bad.play.command_id = "声".repeat(97),
        }
        assert_eq!(voice.try_start_on(&a, bad), Err(Error::InvalidUpdate));
    }
    for bad in ["", "a b", "c\n2", &"声".repeat(97)] {
        assert_eq!(voice.clear(id, bad), Err(CancelError::InvalidId));
    }
    let mut valid = target(id);
    valid.play.command_id = "声".repeat(96);
    valid.play.tts_request_id = "🎧".repeat(80);
    assert_eq!(voice.try_start_on(&a, valid.clone()), Ok(true));
    assert_eq!(
        voice.clear(id, &valid.play.command_id),
        Err(CancelError::Conflict)
    );
    assert_eq!(
        voice.ack_cancel(id, "unknown", &valid),
        Err(CancelError::UnknownCancel)
    );
    assert_eq!(voice.queue(id).unwrap().generation(), 0);
    assert_eq!(voice.clear(id, "c2").unwrap().0.target, Some(valid));
}

#[test]
fn legacy_continuation_keeps_the_original_executor_and_request() {
    let (mut voice, id) = setup();
    let mut part = entry(2);
    part.group = entry(1).group;
    voice.admit(id, vec![entry(1), part]).unwrap();
    let first = ready(&mut voice, id);
    let mut origin = target(id);
    origin.session.generation = 71;
    assert_eq!(voice.try_start_on(&first, origin.clone()), Ok(true));
    assert!(voice.finish(&first));
    let second = ready(&mut voice, id);
    let mut wrong = origin.clone();
    wrong.play.token = 2;
    wrong.play.command_id = "c2".into();
    wrong.session.generation += 1;
    assert_eq!(
        voice.try_start_on(&second, wrong.clone()),
        Err(Error::Conflict)
    );
    wrong.session = origin.session.clone();
    wrong.play.tts_request_id = "f2".into();
    assert_eq!(voice.try_start_on(&second, wrong), Err(Error::Conflict));
    assert_eq!(voice.try_start(&second), Ok(true));
    let current = voice.clear(id, "c3").unwrap().0.target.unwrap();
    assert_eq!(current.session, origin.session);
    assert_eq!(current.play.token, 2);
    assert_eq!(current.play.tts_request_id, origin.play.tts_request_id);
    assert_ne!(current.play.command_id, origin.play.command_id);
}

#[test]
fn clear_does_not_allocate_an_absent_queue_or_recount_an_earlier_cut() {
    let (mut voice, id) = setup();
    let (idle, changed) = voice.clear(id, "idle").unwrap();
    assert!(changed && idle.acknowledged && idle.confirmed);
    assert!(idle.target.is_none() && idle.discarded.is_empty());
    assert_eq!(idle.generation, 0);
    assert!(voice.queue(id).is_none());
    voice.admit(id, vec![entry(1), entry(2)]).unwrap();
    let a = ready(&mut voice, id);
    assert_eq!(voice.clear(id, "idle"), Ok((idle, false)));
    assert_eq!(voice.try_start(&a), Ok(true));
    let b = ready(&mut voice, id);
    let off = voice
        .store()
        .get(id)
        .unwrap()
        .advance(7, "tts", Some(false))
        .unwrap();
    let key = voice.observe_records(id, [json!(off)]).unwrap().remove(0);
    assert_eq!(voice.deliver(&key), Ok(1));
    assert_eq!(voice.queue(id).unwrap().current(), Some(1));
    voice
        .reconfirm_voice(id, |_| Err(Error::InvalidDocument))
        .unwrap_err();
    assert_eq!(voice.try_start_on(&b, target(id)), Err(Error::Suspended));
    let cleared = voice.clear(id, "c2").unwrap().0;
    assert!(cleared.discarded.is_empty());
    let local = cleared.target.unwrap();
    assert_eq!(local.play.token, 1);
    assert_eq!(local.session.worker_id, "replay");
    assert!(
        voice
            .confirm_cancel(id, "c2", &local, Terminal::Cancelled)
            .unwrap()
            .1
    );
    let empty = voice.clear(id, "empty").unwrap().0;
    assert!(empty.confirmed && empty.target.is_none());
    assert_eq!(empty.generation, 2);
    assert!(voice.queue(id).unwrap().suspended());
    assert_eq!(voice.queue(id).unwrap().discarded(), [2]);
}
