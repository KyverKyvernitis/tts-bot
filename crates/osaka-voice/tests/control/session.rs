//! Exercita a sessão de voz e a saída do worker na mesma chamada de consumo.
use crate::{
    control::{accept_cancel, authorization, prove_cancel, snapshot, VoiceControl},
    native, playback,
    support::{command, music, verify, BACK, ON, RESERVATION},
};
use osaka_music::{
    admission::{Admission, QueueState},
    history::Track,
    mixer::{Mixer, FRAME_MS},
    protocol::{Action, Command, Outcome},
    worker::{
        control::{Operation, Request},
        Worker,
    },
    worker_mixer::{Audio, MusicFrame, SpeechFrame},
};
use osaka_voice::{
    pcm::{PcmEvent, PcmSource},
    session::VoiceSession,
    Playback, Terminal,
};
use serde_json::{json, Value};
use std::{
    sync::{mpsc, Arc},
    time::{Duration, Instant},
};
use tts_policy::pending::Entry;

const LIMIT: Duration = Duration::from_secs(5);

fn record(p: &Playback, revision: u64, cut: u64) -> Value {
    json!({
        "type":"guild", "guild_id":p.guild_id, "dashboard_revision":revision,
        "dashboard_section_revisions":{"tts":revision}, "dashboard_changed_sections":["tts"],
        "tts_enabled":revision != cut, "tts_last_disabled_revision":cut
    })
}

pub(super) fn session(p: &Playback) -> VoiceSession {
    let mut voice = VoiceSession::new(p.guild_id, p.session.clone(), 4).unwrap();
    voice
        .observe_records(&p.session, [record(p, 7, 0)])
        .unwrap();
    voice
}

pub(super) fn stage(
    voice: &mut VoiceSession,
    p: &Playback,
    reader: Arc<dyn PcmSource>,
    frames: Option<usize>,
) {
    let entry = Entry {
        token: p.play.token,
        group: "f".into(),
        signature: p.play.tts_request_id.clone(),
    };
    assert!(voice.admit(&p.session, vec![entry]).unwrap().accepted);
    let (receipt, fresh) = voice.prepare(p.clone(), frames, || reader).unwrap();
    assert!(fresh && receipt.frames == 0 && receipt.terminal.is_none());
}

struct Speech {
    cmd: Command,
    p: Playback,
}

impl Speech {
    fn new(cmd: Command, token: u64) -> Self {
        Self {
            p: playback(&cmd, token),
            cmd,
        }
    }
}

struct Lab {
    voice: VoiceSession,
    worker: Worker,
    core: VoiceControl,
    track: u64,
    now: u64,
}

impl Lab {
    fn new(a: &Speech) -> Self {
        let c = &a.cmd;
        let mut worker = Worker::open(c.scope, c.origin.clone(), Mixer::new(1.0, 1.0), 4).unwrap();
        let request = Request {
            scope: c.scope,
            origin: c.origin.clone(),
            command_id: "track".into(),
            deadline_ms: c.deadline_ms,
            action: Operation::Enqueue {
                track: Track::new("track", "synthetic", 12),
                voice_channel_id: 11,
            },
        };
        let reply = request
            .send_at(&mut |b: &[u8]| worker.serve(b, 0), 0)
            .unwrap();
        Self {
            voice: session(&a.p),
            worker,
            core: VoiceControl::new(c.scope, c.origin.clone()),
            track: reply["token"].as_u64().unwrap(),
            now: 0,
        }
    }

    fn authorize(&mut self, s: &Speech) -> Admission {
        let (stamp, current) = authorization(&self.voice, &s.p, &s.cmd).unwrap();
        let now = self.now;
        let intent = self
            .core
            .intent(&s.p, &s.cmd, now, &mut |b: &[u8]| self.worker.serve(b, now))
            .unwrap();
        assert_eq!(intent.frames, 0);
        assert!(self
            .worker
            .prepare(&s.cmd, stamp, current, "test", now)
            .unwrap());
        assert_eq!(self.worker.playback().starts(&s.cmd), 0);
        stamp
    }

    fn check(&mut self, s: &Speech, frames: u64, outcome: Outcome) {
        let now = self.now;
        let progress = self
            .core
            .query(
                &s.p,
                "inspect",
                s.cmd.deadline_ms,
                now,
                &mut |b: &[u8]| self.worker.serve(b, now),
            )
            .unwrap();
        assert_eq!(progress.playback, s.p);
        assert_eq!(progress.frames, frames);
        assert_eq!(progress.is_terminal(), outcome != Outcome::Unknown);
        assert_eq!(progress.outcome, Some(outcome));
        assert_eq!(self.voice.receipt(&s.p).unwrap().frames as u64, frames);
        assert_eq!(
            self.worker.playback().starts(&s.cmd),
            u32::from(frames != 0)
        );
        assert_eq!(
            self.worker
                .playback()
                .music(s.cmd.scope)
                .unwrap()
                .position_ms(),
            now
        );
    }

    fn ready(&mut self, s: &Speech) {
        assert!(self.voice.wait_ready(&s.p, LIMIT).unwrap());
    }

    fn frame(&mut self, s: &Speech, admission: Admission, index: u64) {
        self.ready(s);
        let snapshot = snapshot(&self.voice).unwrap();
        let signal = music(index as i16);
        let track = MusicFrame::pcm(self.track, &signal);
        let event = self
            .voice
            .consume(&s.p, |pcm| {
                let speech = SpeechFrame {
                    play: &s.cmd,
                    admission,
                    snapshot,
                    index,
                    pcm,
                    volume: 1.0,
                };
                let out = self
                    .worker
                    .render(Some(track), Some(speech), self.now)
                    .unwrap();
                assert_eq!(out.speech, Ok(true));
                verify(out.audio, index as i16, true);
            })
            .unwrap();
        assert_eq!(event, PcmEvent::Frame(index as usize));
        self.now += FRAME_MS;
    }

    fn music_only(&mut self, index: i16) {
        let signal = music(index);
        let out = self
            .worker
            .render(Some(MusicFrame::pcm(self.track, &signal)), None, self.now)
            .unwrap();
        verify(out.audio, index, false);
        self.now += FRAME_MS;
    }

    fn silent(&mut self, s: &Speech, expected: PcmEvent) {
        let event = self
            .voice
            .consume(&s.p, |_| panic!("quadro indevido"))
            .unwrap();
        assert_eq!(event, expected);
    }

    fn eof(&mut self, s: &Speech, admission: Admission, index: u64) {
        self.ready(s);
        self.silent(s, PcmEvent::Ended(Terminal::Completed));
        let eof = SpeechFrame {
            play: &s.cmd,
            admission,
            snapshot: snapshot(&self.voice).unwrap(),
            index,
            pcm: &[],
            volume: 1.0,
        };
        assert_eq!(
            self.worker.render(None, Some(eof), self.now).unwrap().audio,
            Audio::Idle
        );
        self.check(s, index, Outcome::Completed);
        assert!(!self.core.blocked());
    }

    fn discard(&mut self, b: &Speech) {
        self.silent(b, PcmEvent::Ended(Terminal::Cancelled));
        assert_eq!(self.voice.receipt(&b.p).unwrap().frames, 0);
        assert!(authorization(&self.voice, &b.p, &b.cmd).is_err());
        assert!(self.core.state(&b.p).is_none());
        assert_eq!(self.worker.playback().starts(&b.cmd), 0);
    }
}

fn playing_and_ready() -> (Lab, Speech, Admission, Speech) {
    let a = Speech::new(command(), RESERVATION);
    let b = Speech::new(
        Command {
            command_id: "next".into(),
            tts_request_id: "next-speech".into(),
            ..command()
        },
        RESERVATION + 1,
    );
    let mut lab = Lab::new(&a);
    stage(&mut lab.voice, &a.p, native::source(3), Some(3));
    let stamp = lab.authorize(&a);
    lab.frame(&a, stamp, 0);
    stage(&mut lab.voice, &b.p, native::source(1), Some(1));
    lab.ready(&a);
    lab.ready(&b);
    assert_eq!(lab.voice.queue().unwrap().current(), Some(a.p.play.token));
    assert_eq!(lab.voice.queue().unwrap().reserved(), Some(b.p.play.token));
    assert!(authorization(&lab.voice, &b.p, &b.cmd).is_err());
    lab.silent(&b, PcmEvent::Pending);
    (lab, a, stamp, b)
}

#[test]
fn authorization_requires_the_real_reservation_and_its_original_stamp() {
    let a = Speech::new(command(), RESERVATION);
    let mut lab = Lab::new(&a);
    assert!(authorization(&lab.voice, &a.p, &a.cmd).is_err());
    stage(&mut lab.voice, &a.p, native::source(1), Some(1));
    lab.ready(&a);
    for (name, number) in [("other", 1), ("f", 2)] {
        let mut wrong = a.cmd.clone();
        let Action::Play { group, part, .. } = &mut wrong.action else {
            unreachable!()
        };
        *group = name.into();
        *part = number;
        assert!(authorization(&lab.voice, &a.p, &wrong).is_err());
    }
    let mut incomplete = record(&a.p, 9, 0);
    incomplete
        .as_object_mut()
        .unwrap()
        .remove("tts_last_disabled_revision");
    assert!(lab
        .voice
        .observe_records(&a.p.session, [incomplete])
        .is_err());
    assert!(snapshot(&lab.voice).is_err());
    assert!(authorization(&lab.voice, &a.p, &a.cmd).is_err());
    lab.silent(&a, PcmEvent::Pending);
    lab.voice
        .observe_records(&a.p.session, [record(&a.p, 9, 0)])
        .unwrap();
    assert_eq!(
        snapshot(&lab.voice).unwrap(),
        QueueState { revision: 9, ..ON }
    );
    let stamp = lab.authorize(&a);
    assert_eq!(stamp, ON.admission(Some(RESERVATION)));
    lab.frame(&a, stamp, 0);
    lab.eof(&a, stamp, 1);
}

#[test]
fn panel_keeps_playing_and_revokes_prefetched_even_when_disable_was_missed() {
    for rev in [8, 9] {
        let (mut lab, a, stamp, b) = playing_and_ready();
        lab.voice
            .observe_records(&a.p.session, [record(&a.p, rev, 8)])
            .unwrap();
        let current = snapshot(&lab.voice).unwrap();
        assert_eq!(
            current,
            QueueState {
                revision: rev,
                enabled: rev == 9,
                ..BACK
            }
        );
        assert_eq!(lab.worker.observe_queue(current).unwrap(), None);
        assert_eq!(lab.voice.queue().unwrap().discarded(), &[b.p.play.token]);
        assert_eq!(lab.voice.queue().unwrap().current(), Some(a.p.play.token));
        lab.discard(&b);
        lab.frame(&a, stamp, 1);
        lab.frame(&a, stamp, 2);
        lab.eof(&a, stamp, 3);
        assert!(lab.voice.queue().unwrap().next().is_none());
        lab.discard(&b);
    }
}

#[test]
fn natural_eof_releases_the_same_prefetched_reservation_once() {
    let (mut lab, a, stamp, b) = playing_and_ready();
    lab.frame(&a, stamp, 1);
    lab.frame(&a, stamp, 2);
    lab.eof(&a, stamp, 3);
    assert!(accept_cancel(&mut lab.voice, &a.p, "late").is_err());
    let next = lab.authorize(&b);
    assert_eq!(next, ON.admission(Some(b.p.play.token)));
    lab.frame(&b, next, 0);
    lab.eof(&b, next, 1);
    assert!(lab.voice.queue().unwrap().discarded().is_empty());
}

#[test]
fn clear_requires_proof_from_a_even_after_b_is_discarded() {
    let (mut lab, a, _, b) = playing_and_ready();
    assert!(accept_cancel(&mut lab.voice, &b.p, "wrong").is_err());
    assert_eq!(lab.voice.queue().unwrap().reserved(), Some(b.p.play.token));
    let cut = Command {
        command_id: "cut".into(),
        action: Action::Cancel,
        ..a.cmd.clone()
    };
    let now = lab.now;
    lab.core
        .cancel(&a.p, "cut", cut.deadline_ms, now, &mut |bytes: &[u8]| {
            lab.worker.serve(bytes, now)
        })
        .unwrap();
    let ack = accept_cancel(&mut lab.voice, &a.p, "cut").unwrap();
    assert!(ack.acknowledged && !ack.confirmed);
    assert_eq!(ack.target.as_ref(), Some(&a.p));
    assert_eq!(ack.discarded, vec![b.p.play.token]);
    assert_eq!(ack.generation, 1);
    lab.worker.acknowledge_cancel(&cut).unwrap();
    lab.discard(&b);
    assert!(prove_cancel(&mut lab.voice, &a.p, "cut").is_err());
    assert!(prove_cancel(&mut lab.voice, &b.p, "cut").is_err());
    assert!(snapshot(&lab.voice).is_err());
    lab.check(&a, 1, Outcome::Unknown);
    assert!(lab.core.blocked());
    assert!(lab.core.state(&a.p).unwrap().cancel_acknowledged);
    lab.silent(&a, PcmEvent::Ended(Terminal::Cancelled));
    lab.music_only(1);
    assert_eq!(lab.voice.queue().unwrap().current(), Some(a.p.play.token));
    let proof = prove_cancel(&mut lab.voice, &a.p, "cut").unwrap();
    assert!(proof.confirmed && proof.acknowledged);
    assert_eq!(proof.outcome, Some(Terminal::Cancelled));
    assert_eq!(accept_cancel(&mut lab.voice, &a.p, "cut").unwrap(), proof);
    lab.check(&a, 1, Outcome::Unknown);
    lab.worker.confirm_cancel(&cut).unwrap();
    lab.check(&a, 1, Outcome::Cancelled);
    assert!(!lab.core.blocked());
    assert_eq!(
        snapshot(&lab.voice).unwrap(),
        QueueState {
            generation: 1,
            ..ON
        }
    );
}

struct Observed {
    reader: Arc<native::SourceHandle>,
    entered: mpsc::Sender<()>,
}

impl PcmSource for Observed {
    fn read_frame(&self) -> Result<Vec<u8>, String> {
        self.entered.send(()).unwrap();
        PcmSource::read_frame(self.reader.as_ref())
    }

    fn cancel(&self) {
        self.reader.cancel();
    }

    fn reaped(&self) -> bool {
        self.reader.reaped()
    }
}

#[test]
fn a_stalled_pipe_keeps_music_and_another_guild_running() {
    let a = Speech::new(command(), RESERVATION);
    let mut other = command();
    other.scope.guild_id += 1;
    let b = Speech::new(other, RESERVATION);
    let mut slow = Lab::new(&a);
    let mut fast = Lab::new(&b);
    let replay = native::buffer();
    let reader = native::spawn(replay.clone());
    let (entered, reading) = mpsc::channel();
    let probe = Arc::new(Observed {
        reader: reader.clone(),
        entered,
    });
    stage(&mut slow.voice, &a.p, probe, None);
    slow.authorize(&a);
    reading.recv_timeout(LIMIT).unwrap();
    assert!(!slow
        .voice
        .wait_ready(&a.p, Duration::from_millis(25))
        .unwrap());
    stage(&mut fast.voice, &b.p, native::source(20), Some(20));
    let stamp = fast.authorize(&b);
    fast.ready(&b);
    let start = Instant::now();
    for i in 0..20 {
        slow.silent(&a, PcmEvent::Pending);
        slow.music_only(i as i16);
        fast.frame(&b, stamp, i);
    }
    fast.eof(&b, stamp, 20);
    assert!(!reader.reaped() && !replay.snapshot().ended);
    assert!(reading.try_recv().is_err());
    eprintln!(
        "20 quadros mistos e 20 de música com leitura parada em {:?}",
        start.elapsed()
    );
    slow.voice
        .observe_records(&a.p.session, [record(&a.p, 9, 8)])
        .unwrap();
    let current = snapshot(&slow.voice).unwrap();
    assert_eq!(
        slow.worker.observe_queue(current).unwrap(),
        Some(a.cmd.command_id.clone())
    );
    slow.ready(&a);
    slow.silent(&a, PcmEvent::Ended(Terminal::Cancelled));
    slow.check(&a, 0, Outcome::Cancelled);
    assert!(reader.reaped());
    assert_eq!(
        fast.core.state(&b.p).unwrap().outcome,
        Some(Outcome::Completed)
    );
}

#[test]
fn two_parts_share_the_request_but_never_the_reservation_or_the_cut() {
    let a = Speech::new(command(), RESERVATION);
    let mut second = command();
    second.command_id = "part-2".into();
    if let Action::Play { text, part, .. } = &mut second.action {
        *part = 2;
        *text = "continuação".into();
    }
    let b = Speech::new(second, RESERVATION + 1);
    let mut lab = Lab::new(&a);
    let entries = [&a, &b].map(|s| Entry {
        token: s.p.play.token,
        group: "f".into(),
        signature: s.cmd.command_id.clone(),
    });
    assert!(
        lab.voice
            .admit(&a.p.session, entries.into())
            .unwrap()
            .accepted
    );
    let mut unexpected = |_: &[u8]| panic!("comando repetido ou fora de ordem");
    assert!(lab.core.intent(&b.p, &b.cmd, 0, &mut unexpected).is_err());
    lab.voice
        .prepare(a.p.clone(), Some(1), || native::source(1))
        .unwrap();
    let first = lab.authorize(&a);
    lab.frame(&a, first, 0);
    lab.voice
        .prepare(b.p.clone(), Some(1), || native::source(1))
        .unwrap();
    lab.ready(&b);
    assert!(authorization(&lab.voice, &b.p, &b.cmd).is_err());
    lab.eof(&a, first, 1);
    let next = lab.authorize(&b);
    assert_ne!(next.token, first.token);
    let replay = lab
        .core
        .intent(&a.p, &a.cmd, lab.now, &mut unexpected)
        .unwrap();
    assert_eq!(replay.outcome, Some(Outcome::Completed));
    assert!(lab
        .core
        .cancel(&a.p, "late", a.cmd.deadline_ms, lab.now, &mut unexpected)
        .is_err());
    assert!(accept_cancel(&mut lab.voice, &a.p, "late").is_err());
    assert!(lab.core.blocked());
    lab.frame(&b, next, 0);
    lab.eof(&b, next, 1);
}
