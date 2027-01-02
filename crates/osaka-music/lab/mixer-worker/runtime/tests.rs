use super::*;
use osaka_music::{history::Track, protocol::Command};
use std::path::PathBuf;

struct Lab(PathBuf);

impl Drop for Lab {
    fn drop(&mut self) {
        fs::remove_dir_all(&self.0).unwrap();
    }
}

fn setup() -> (Lab, Session, Command) {
    let path = std::env::temp_dir().join(format!(
        "worker-lifecycle-{}-{}",
        std::process::id(),
        std::thread::current().name().unwrap()
    ));
    fs::create_dir(&path).unwrap();
    let scope = Scope {
        bot_id: 41,
        guild_id: 42,
    };
    let cfg = Config {
        state: path.clone(),
        capture: None,
        origin: Origin {
            worker_id: "lab".into(),
            generation: 7,
        },
        bot: 41,
        guilds: vec![42],
        duck: 0.25,
        manual: true,
        ready: false,
        start_ms: 20,
        limit: None,
    };
    let session = Session::open(&cfg, scope).unwrap();
    let play = Command {
        scope,
        origin: cfg.origin,
        command_id: "play".into(),
        tts_request_id: "speech".into(),
        deadline_ms: 1_000,
        action: Action::Play {
            text: "synthetic".into(),
            engine: "test".into(),
            voice: "pt".into(),
            format: "pcm".into(),
            group: "f".into(),
            part: 1,
        },
    };
    (Lab(path), session, play)
}

fn send(session: &mut Session, cmd: &Command, op: Operation, now: u64) -> Value {
    let r = Request {
        scope: cmd.scope,
        origin: cmd.origin.clone(),
        command_id: cmd.command_id.clone(),
        deadline_ms: cmd.deadline_ms,
        action: op,
    };
    r.send_at(
        &mut |bytes: &[u8]| session.serve(r.clone(), bytes, now, true),
        now,
    )
    .unwrap()
}

fn lookup(s: &mut Session, play: &Command, now: u64) -> Value {
    let q = Command {
        command_id: "query".into(),
        deadline_ms: 90_000,
        action: Action::Query {
            target_command_id: play.command_id.clone(),
        },
        ..play.clone()
    };
    send(s, &q, Operation::Query(q.clone()), now)
}

#[test]
fn expired_reader_has_a_partial_receipt_and_releases_only_its_own_slot() {
    let (_dir, mut s, play) = setup();
    let music = Command {
        command_id: "music".into(),
        ..play.clone()
    };
    let op = Operation::Enqueue {
        track: Track::new("track", "synthetic", 1),
        voice_channel_id: 10,
    };
    assert_eq!(send(&mut s, &music, op, 0)["ok"], true);
    assert_eq!(
        send(&mut s, &play, Operation::Tts(play.clone()), 0)["status"],
        "pending"
    );
    for i in 1..=50 {
        s.render(i * 20, i * 20, Instant::now(), true).unwrap();
    }
    let end = lookup(&mut s, &play, 1000);
    assert_eq!(end["frames"], 49);
    assert_eq!(end["receipt"]["outcome"], "partial");
    assert_eq!(
        s.worker.playback().music(play.scope).unwrap().position_ms(),
        1000
    );
    let next = Command {
        command_id: "new".into(),
        tts_request_id: "other".into(),
        deadline_ms: 90_000,
        ..play.clone()
    };
    assert_eq!(
        send(&mut s, &next, Operation::Tts(next.clone()), 1000)["fresh"],
        true
    );
    s.render(1020, 1020, Instant::now(), true).unwrap();
    assert_eq!(lookup(&mut s, &next, 1020)["frames"], 1);
    assert_eq!(lookup(&mut s, &play, 1020)["receipt"], end["receipt"]);
}

#[test]
fn expiry_before_the_first_callback_never_becomes_a_confirmed_play() {
    let (_dir, mut s, play) = setup();
    assert_eq!(
        send(&mut s, &play, Operation::Tts(play.clone()), 0)["ok"],
        true
    );
    s.render(1000, 20, Instant::now(), true).unwrap();
    let end = lookup(&mut s, &play, 1100);
    assert_eq!(end["frames"], 0);
    assert_eq!(end["receipt"]["outcome"], "failed_before_start");
    assert_eq!(end["receipt"]["first_frame_observed"], false);
}

#[test]
fn damaged_recovery_record_cannot_reset_the_generation() {
    let (dir, s, play) = setup();
    drop(s);
    let log = dir.0.join("41-42.log");
    fs::write(&log, "generation 7\nrequest incom").unwrap();
    assert!(Fence::acquire(&dir.0, play.scope, 8).is_err());
    assert_eq!(
        fs::read_to_string(log).unwrap(),
        "generation 7\nrequest incom"
    );
}
