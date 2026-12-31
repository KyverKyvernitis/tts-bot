//! #57. Uma leitura parada só ocupa seu próprio leitor. Os demais
//! comandos rodam na mesma thread que consulta o consumidor.
use crate::native::{buffer, sample, source, spawn, SourceHandle};
use crate::playback;
use osaka_store::GuildDocument;
use osaka_voice::{
    pcm::{PcmEvent, PcmSource},
    session::{SessionError, VoiceSession},
    Playback, Terminal,
};
use serde_json::{json, Value};
use std::sync::{mpsc, Arc};
use std::time::{Duration, Instant};
use tts_policy::pending::Entry;

const LIMIT: Duration = Duration::from_secs(5);

fn doc(p: &Playback, revision: u64, cut: u64) -> Value {
    json!({
        "type":"guild","guild_id":p.guild_id,"dashboard_revision":revision,
        "dashboard_section_revisions":{"tts":revision}, "dashboard_changed_sections":["tts"],
        "tts_enabled":revision != cut, "tts_last_disabled_revision":cut
    })
}

fn open(id: &str) -> (VoiceSession, Playback) {
    let p = playback(id.parse().unwrap(), 1);
    let mut voice = VoiceSession::new(p.guild_id, p.session.clone(), 4).unwrap();
    voice.observe_records(&p.session, [doc(&p, 7, 0)]).unwrap();
    (voice, p)
}

fn entry(token: u64, group: &str) -> Entry {
    Entry {
        token,
        group: group.into(),
        signature: token.to_string(),
    }
}

fn admit(voice: &mut VoiceSession, p: &Playback) {
    assert!(
        voice
            .admit(
                &p.session,
                vec![entry(p.play.token, &p.play.tts_request_id)]
            )
            .unwrap()
            .accepted
    );
}

fn tick(voice: &mut VoiceSession, p: &Playback, expected: PcmEvent) {
    assert!(voice.wait_ready(p, LIMIT).unwrap());
    let mut called = false;
    let result = voice
        .consume(p, |pcm| {
            let PcmEvent::Frame(i) = expected else {
                panic!("saída indevida")
            };
            assert!(pcm == &sample(i));
            called = true;
        })
        .unwrap();
    assert_eq!(called, matches!(expected, PcmEvent::Frame(_)));
    assert_eq!(result, expected);
}

struct Observed {
    reader: Arc<SourceHandle>,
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
fn a_blocked_pipe_cannot_hold_the_panel_clear_or_another_guild() {
    for panel in [false, true] {
        let (mut slow, a) = open("1");
        let (mut fast, b) = open("2");
        admit(&mut slow, &a);
        admit(&mut fast, &b);
        let replay = buffer();
        let reader = spawn(replay.clone());
        let (entered, reading) = mpsc::channel();
        slow.prepare(a.clone(), None, || {
            Arc::new(Observed {
                reader: reader.clone(),
                entered,
            })
        })
        .unwrap();
        reading.recv_timeout(LIMIT).unwrap();
        assert!(!slow.wait_ready(&a, Duration::from_millis(25)).unwrap());
        let start = Instant::now();
        for _ in 0..1000 {
            assert_eq!(slow.consume(&a, |_| panic!()).unwrap(), PcmEvent::Pending);
        }
        let probes = start.elapsed();
        fast.prepare(b.clone(), Some(20), || source(20)).unwrap();
        for i in 0..20 {
            tick(&mut fast, &b, PcmEvent::Frame(i));
        }
        tick(&mut fast, &b, PcmEvent::Ended(Terminal::Completed));
        assert!(!reader.reaped() && !replay.snapshot().ended);
        assert!(reading.try_recv().is_err());
        // Uma atualização válida sem corte também precisa prosseguir com o pipe aberto.
        slow.observe_records(&a.session, [doc(&a, 8, 0)]).unwrap();
        assert_eq!(slow.queue().unwrap().snapshot().unwrap().revision, 8);
        let cut = Instant::now();
        if panel {
            slow.observe_records(&a.session, [doc(&a, 10, 9)]).unwrap();
        } else {
            let (receipt, changed) = slow.clear(&a.session, "clear").unwrap();
            assert!(changed && receipt.confirmed && receipt.target.is_none());
        }
        tick(&mut slow, &a, PcmEvent::Ended(Terminal::Cancelled));
        let elapsed = cut.elapsed();
        eprintln!("painel={panel}, 1000 Pending {probes:?}, corte até terminal {elapsed:?}");
        assert!(elapsed < LIMIT && reader.cancelled() && reader.reaped());
        assert_eq!(slow.receipt(&a).unwrap().frames, 0);
        assert_eq!(fast.receipt(&b).unwrap().frames, 20);
        assert_eq!(slow.queue().unwrap().discarded(), [1]);
        assert!(!replay.snapshot().closed);
        replay.finish(None);
    }
}

#[test]
fn clear_wakes_both_the_playing_pipe_and_the_next_reservation() {
    let (mut voice, a) = open("1");
    let b = playback(a.guild_id, 2);
    let replay = buffer();
    for i in 0..64 {
        replay.append(&sample(i)).unwrap();
    }
    let first = spawn(replay.clone());
    let waiting = spawn(buffer());
    let (entered, reading) = mpsc::channel();
    admit(&mut voice, &a);
    voice
        .prepare(a.clone(), None, || {
            Arc::new(Observed {
                reader: first.clone(),
                entered,
            })
        })
        .unwrap();
    // A quantidade disponível depende da retenção de dados no pipe do FFmpeg.
    let mut delivered = 0;
    loop {
        reading.recv_timeout(LIMIT).unwrap();
        let timeout = if delivered == 0 {
            LIMIT
        } else {
            Duration::from_millis(100)
        };
        if !voice.wait_ready(&a, timeout).unwrap() {
            break;
        }
        assert!(delivered < 64);
        tick(&mut voice, &a, PcmEvent::Frame(delivered));
        delivered += 1;
    }
    assert!(delivered > 0);
    admit(&mut voice, &b);
    let (entered, reading) = mpsc::channel();
    voice
        .prepare(b.clone(), None, || {
            Arc::new(Observed {
                reader: waiting.clone(),
                entered,
            })
        })
        .unwrap();
    reading.recv_timeout(LIMIT).unwrap();
    assert!(!voice.wait_ready(&b, Duration::from_millis(25)).unwrap());
    let start = Instant::now();
    let (cut, changed) = voice.clear(&a.session, "both").unwrap();
    assert!(changed && !cut.confirmed);
    assert_eq!(cut.target.as_ref(), Some(&a));
    assert_eq!(cut.discarded, [2]);
    assert!(voice.ack_cancel("both", &a).unwrap().1);
    assert!(voice.confirm_cancel("both", &a).is_err());
    tick(&mut voice, &b, PcmEvent::Ended(Terminal::Cancelled));
    tick(&mut voice, &a, PcmEvent::Ended(Terminal::Cancelled));
    assert_eq!(voice.receipt(&a).unwrap().frames, delivered);
    assert_eq!(voice.receipt(&b).unwrap().frames, 0);
    assert_eq!(voice.queue().unwrap().current(), Some(1));
    let (proof, fresh) = voice.confirm_cancel("both", &a).unwrap();
    let elapsed = start.elapsed();
    assert!(fresh && proof.confirmed && elapsed < LIMIT);
    assert_eq!(voice.clear(&a.session, "both").unwrap(), (proof, false));
    assert_eq!(voice.queue().unwrap().current(), None);
    assert!(first.reaped() && waiting.reaped() && !replay.snapshot().closed);
    eprintln!("dois pipes, {delivered} quadros, corte até confirmação {elapsed:?}");
    replay.finish(None);
}

#[test]
fn cuts_without_a_target_retire_prefetch_even_if_the_mixer_never_polls_again() {
    let (mut voice, a) = open("1");
    for i in 1..=4 {
        let p = playback(a.guild_id, i);
        admit(&mut voice, &p);
        let reader = source(1);
        voice
            .prepare(p.clone(), Some(1), || reader.clone())
            .unwrap();
        assert!(voice.wait_ready(&p, LIMIT).unwrap());
        let (cut, fresh) = voice.clear(&p.session, &format!("cut-{i}")).unwrap();
        assert!(fresh && cut.target.is_none() && cut.confirmed);
        assert_eq!(
            voice.receipt(&p).unwrap().terminal,
            Some(Terminal::Cancelled)
        );
        assert!(reader.reaped());
        assert_eq!(Arc::strong_count(&reader), 1);
    }
    let mut next = playback(a.guild_id, 5);
    next.session.generation += 1;
    voice.rebind(next.session.clone()).unwrap();
    admit(&mut voice, &next);
    let mut stale = next.clone();
    stale.play.tts_request_id = a.play.tts_request_id;
    assert_eq!(
        voice.prepare(stale, None, || panic!("pedido descartado")),
        Err(SessionError::Conflict)
    );
    voice.prepare(next.clone(), None, || source(1)).unwrap();
    tick(&mut voice, &next, PcmEvent::Frame(0));
    tick(&mut voice, &next, PcmEvent::Ended(Terminal::Completed));
}

#[test]
fn request_identity_and_multipart_continuity_are_checked_before_reserving() {
    let (mut voice, a) = open("1");
    let mut b = playback(a.guild_id, 2);
    let c = playback(a.guild_id, 3);
    assert!(voice
        .admit(&a.session, vec![entry(9, "ok"), entry(0, "bad")])
        .is_err());
    assert!(voice.queue().is_none());
    assert!(
        voice
            .admit(
                &a.session,
                vec![entry(1, "A"), entry(2, "A"), entry(3, "C")]
            )
            .unwrap()
            .accepted
    );
    voice.prepare(a.clone(), None, || source(1)).unwrap();
    tick(&mut voice, &a, PcmEvent::Frame(0));
    assert!(voice
        .prepare(b.clone(), None, || panic!("pedido trocado"))
        .is_err());
    assert_eq!(voice.queue().unwrap().next(), Some(2));
    b.play.tts_request_id.clone_from(&a.play.tts_request_id);
    voice.prepare(b.clone(), None, || source(1)).unwrap();
    tick(&mut voice, &b, PcmEvent::Pending);
    tick(&mut voice, &a, PcmEvent::Ended(Terminal::Completed));
    tick(&mut voice, &b, PcmEvent::Frame(0));
    tick(&mut voice, &b, PcmEvent::Ended(Terminal::Completed));
    let mut collision = c.clone();
    collision.play.tts_request_id = a.play.tts_request_id;
    assert!(voice
        .prepare(collision, None, || panic!("repetição"))
        .is_err());
    assert_eq!(voice.queue().unwrap().next(), Some(3));
    voice.prepare(c.clone(), None, || source(1)).unwrap();
    tick(&mut voice, &c, PcmEvent::Frame(0));
    tick(&mut voice, &c, PcmEvent::Ended(Terminal::Completed));
}

#[test]
fn only_the_replay_may_be_shared_across_guilds() {
    let (mut first, a) = open("1");
    let (mut second, b) = open("2");
    admit(&mut first, &a);
    admit(&mut second, &b);
    let replay = buffer();
    replay.append(&sample(0)).unwrap();
    replay.finish(None);
    let one = spawn(replay.clone());
    first.prepare(a.clone(), None, || one.clone()).unwrap();
    assert!(first.wait_ready(&a, LIMIT).unwrap());
    assert!(second.prepare(b.clone(), None, || one.clone()).is_err());
    assert!(!one.cancelled());
    let c = playback(b.guild_id, 2);
    admit(&mut second, &c);
    second
        .prepare(c.clone(), None, || spawn(replay.clone()))
        .unwrap();
    first.clear(&a.session, "cut").unwrap();
    tick(&mut first, &a, PcmEvent::Ended(Terminal::Cancelled));
    tick(&mut second, &c, PcmEvent::Frame(0));
    tick(&mut second, &c, PcmEvent::Ended(Terminal::Completed));
    assert!(!replay.snapshot().closed);
}

#[test]
fn only_a_current_read_can_repair_a_conflict_and_recover_the_panel_receipt() {
    let (mut voice, a) = open("1");
    admit(&mut voice, &a);
    voice.prepare(a.clone(), None, || source(1)).unwrap();
    let mut bad = doc(&a, 7, 7);
    bad["dashboard_revision"] = Value::Null;
    assert!(voice.observe_records(&a.session, [bad]).is_err());
    assert!(voice.observe_records(&a.session, [doc(&a, 9, 0)]).is_err());
    tick(&mut voice, &a, PcmEvent::Pending);
    let mut stale = a.session.clone();
    stale.generation -= 1;
    assert!(voice
        .reconfirm_voice(&stale, |_| panic!("sessão antiga"))
        .is_err());
    let current = doc(&a, 10, 9);
    let keys = voice
        .reconfirm_voice(&a.session, |_| {
            GuildDocument::from_records([current.clone()])
        })
        .unwrap();
    assert_eq!(keys.len(), 1);
    assert!(voice
        .observe_records(&a.session, [current])
        .unwrap()
        .is_empty());
    assert_eq!(voice.pending_panel(&a.session).unwrap(), keys);
    assert!(voice.confirm_panel(&stale, &keys[0]).is_err());
    for _ in 0..2 {
        voice.confirm_panel(&a.session, &keys[0]).unwrap();
    }
    assert!(voice.pending_panel(&a.session).unwrap().is_empty());
    tick(&mut voice, &a, PcmEvent::Ended(Terminal::Cancelled));
    assert_eq!(voice.queue().unwrap().discarded(), [1]);
}
