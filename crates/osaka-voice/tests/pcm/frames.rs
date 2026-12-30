//! #49. Dados reais do pipe local. Ler um bloco e entregá-lo ao consumidor
//! são eventos distintos, ordenados com as observações do painel.
use crate::native::{buffer, sample, source, spawn, SourceHandle};
use crate::{playback, reserve, setup};
use osaka_store::GuildId;
use osaka_voice::pcm::{PcmEvent, PcmExecutor, PcmSource};
use osaka_voice::{ClearReceipt, Terminal, VoiceConsumer};
use serde_json::json;
use std::sync::{mpsc, Arc};
use std::thread;
use std::time::{Duration, Instant};

const LIMIT: Duration = Duration::from_secs(3);

fn prepare(
    voice: &mut VoiceConsumer,
    id: GuildId,
    token: u64,
    reader: &Arc<SourceHandle>,
    expected: Option<usize>,
) -> PcmExecutor {
    let r = reserve(voice, id, token);
    voice
        .prepare_pcm(r, playback(id, token), reader.clone(), expected)
        .unwrap()
}

// Confere cada par estéreo, inclusive o sinal, a ordem dos canais e o
// deslocamento entre quadros. O índice vem do ensaio, nunca da fonte.
fn accept(exec: &mut PcmExecutor, voice: &mut VoiceConsumer, index: usize) {
    let mut output = None;
    let event = exec.consume(voice, |frame: &[u8; 3840]| output = Some(*frame));
    assert_eq!(event, PcmEvent::Frame(index));
    assert_eq!(exec.frames(), index + 1);
    for (j, pair) in output.unwrap().as_chunks::<4>().0.iter().enumerate() {
        let l = i16::from_le_bytes([pair[0], pair[1]]);
        let r = i16::from_le_bytes([pair[2], pair[3]]);
        let expected = (
            1 + (index + j) % 30000,
            1 + (17 + 3 * index + 7 * j) % 30000,
        );
        assert_eq!(
            (l, r),
            (expected.0 as i16, -(expected.1 as i16)),
            "quadro {index}, par {j}"
        );
    }
}

fn silent(exec: &mut PcmExecutor, voice: &mut VoiceConsumer, expected: PcmEvent) {
    let before = exec.frames();
    assert_eq!(exec.consume(voice, |_| panic!("saída indevida")), expected);
    assert_eq!(exec.frames(), before);
}

fn end(exec: &mut PcmExecutor, voice: &mut VoiceConsumer, result: Terminal) {
    for _ in 0..2 {
        exec.read();
        silent(exec, voice, PcmEvent::Ended(result));
    }
}

#[test]
fn fragmented_stereo_input_reaches_the_consumer_once_per_complete_frame() {
    let (mut voice, id) = setup();
    let replay = buffer();
    let reader = spawn(replay.clone());
    let mut exec = prepare(&mut voice, id, 1, &reader, None);
    let bytes: Vec<_> = (0..3).flat_map(sample).collect();
    // Esperar o envio de cada fragmento impede o replay de fundir todos
    // em uma leitura. Quebrar tanto as amostras como os pares e quadros.
    let mut start = 0;
    for stop in [1, 3, 3839, 3841, 7683, bytes.len()] {
        replay.append(&bytes[start..stop]).unwrap();
        let deadline = Instant::now() + LIMIT;
        while reader.snapshot().input_bytes != stop as u64 {
            assert!(Instant::now() < deadline, "fragmento {start}..{stop}");
            thread::sleep(Duration::from_millis(1));
        }
        start = stop;
    }
    replay.finish(None);
    for i in 0..3 {
        silent(&mut exec, &mut voice, PcmEvent::Pending);
        exec.read();
        exec.read();
        assert_eq!(reader.snapshot().frames, i as u64 + 1);
        assert_eq!(exec.frames(), i);
        assert_eq!(voice.queue(id).unwrap().current(), (i > 0).then_some(1));
        accept(&mut exec, &mut voice, i);
        assert_eq!(voice.queue(id).unwrap().current(), Some(1));
    }
    end(&mut exec, &mut voice, Terminal::Completed);
    assert_eq!(voice.queue(id).unwrap().current(), None);
    let state = reader.snapshot();
    assert!(state.reaped && !state.cancelled && state.error.is_none());
    assert_eq!((state.input_bytes, state.frames), (11520, 3));
}

#[test]
fn empty_short_or_failed_input_never_completes_or_plays_a_padded_tail() {
    for (full, tail, expected, error) in [
        (0, 0, None, None),
        (0, 0, None, Some("falha da fonte")),
        (0, 3836, None, None),
        (1, 3836, None, None),
        (1, 1, None, None),
        (1, 2, None, None),
        (1, 3, None, None),
        (2, 0, Some(3), None),
    ] {
        let (mut voice, id) = setup();
        let replay = buffer();
        for i in 0..full {
            replay.append(&sample(i)).unwrap();
        }
        replay.append(&sample(full)[..tail]).unwrap();
        replay.finish(error.map(str::to_owned));
        let reader = spawn(replay);
        let mut exec = prepare(&mut voice, id, 1, &reader, expected);
        for i in 0..full {
            exec.read();
            accept(&mut exec, &mut voice, i);
        }
        end(&mut exec, &mut voice, Terminal::Partial);
        assert_eq!(exec.frames(), full);
        let state = reader.snapshot();
        assert!(state.reaped);
        assert_eq!(state.input_bytes, (full * 3840 + tail) as u64);
        if tail == 3836 {
            assert_eq!(state.frames, full as u64 + 1); // o nativo preencheu quatro bytes
        }
        if let Some(reason) = error {
            assert!(state.error.unwrap().contains(reason));
        }
        let queue = voice.queue(id).unwrap();
        assert_eq!((queue.reserved(), queue.current()), (None, None));
    }
}

fn cut(voice: &mut VoiceConsumer, id: GuildId, revision: u64) {
    voice
        .observe_records(
            id,
            [json!({
                "guild_id":id,"type":"guild","dashboard_revision":revision,
                "dashboard_section_revisions":{"tts":revision},"dashboard_changed_sections":["tts"],
                "tts_enabled":revision == 9,"tts_last_disabled_revision":8
            })],
        )
        .unwrap();
}

#[test]
fn a_panel_cut_before_consumption_revokes_even_a_prefetched_frame() {
    for prefetched in [false, true] {
        for revision in [8, 9] {
            let (mut voice, id) = setup();
            let reader = source(2);
            let mut exec = prepare(&mut voice, id, 1, &reader, Some(2));
            if prefetched {
                exec.read();
            }
            assert_eq!(reader.snapshot().frames, u64::from(prefetched));
            assert_eq!(voice.queue(id).unwrap().reserved(), Some(1));
            cut(&mut voice, id, revision);
            end(&mut exec, &mut voice, Terminal::Cancelled);
            assert_eq!(exec.frames(), 0);
            assert!(reader.snapshot().reaped);
            let queue = voice.queue(id).unwrap();
            assert_eq!((queue.reserved(), queue.current()), (None, None));
            assert_eq!(queue.discarded(), [1]);
        }
    }
}

#[test]
fn a_missing_cut_holds_the_first_frame_until_the_same_revision_is_complete() {
    for marker in [0, 8] {
        let (mut voice, id) = setup();
        let reader = source(1);
        let mut exec = prepare(&mut voice, id, 1, &reader, Some(1));
        exec.read();
        let mut nine = json!({
            "guild_id":id, "type":"guild", "dashboard_revision":9,
            "dashboard_section_revisions":{"tts":9}, "dashboard_changed_sections":["tts"],
            "tts_enabled":true
        });
        assert!(voice.observe_records(id, [nine.clone()]).is_err());
        assert!(voice.queue(id).unwrap().suspended());
        silent(&mut exec, &mut voice, PcmEvent::Pending);
        exec.read();
        assert_eq!(reader.snapshot().frames, 1);
        assert_eq!(voice.queue(id).unwrap().reserved(), Some(1));
        nine["tts_last_disabled_revision"] = json!(marker);
        voice.observe_records(id, [nine]).unwrap();
        if marker == 0 {
            accept(&mut exec, &mut voice, 0);
            end(&mut exec, &mut voice, Terminal::Completed);
            assert!(voice.queue(id).unwrap().discarded().is_empty());
        } else {
            end(&mut exec, &mut voice, Terminal::Cancelled);
            assert_eq!(exec.frames(), 0);
            assert_eq!(voice.queue(id).unwrap().discarded(), [1]);
        }
        assert!(reader.reaped());
    }
}

#[test]
fn a_cut_between_frames_preserves_a_but_drops_the_waiting_reader() {
    let (mut voice, id) = setup();
    let (first, next) = (source(3), source(1));
    let mut a = prepare(&mut voice, id, 1, &first, Some(3));
    a.read();
    accept(&mut a, &mut voice, 0);
    let mut b = prepare(&mut voice, id, 2, &next, Some(1));
    b.read();
    silent(&mut b, &mut voice, PcmEvent::Pending);
    a.read();
    cut(&mut voice, id, 8);
    assert_eq!(voice.queue(id).unwrap().current(), Some(1));
    assert_eq!(voice.queue(id).unwrap().discarded(), [2]);
    end(&mut b, &mut voice, Terminal::Cancelled);
    assert!(next.snapshot().reaped);
    assert_eq!(b.frames(), 0);
    accept(&mut a, &mut voice, 1);
    a.read();
    accept(&mut a, &mut voice, 2);
    end(&mut a, &mut voice, Terminal::Completed);
    assert!(first.snapshot().reaped && !first.cancelled());
    assert_eq!(voice.queue(id).unwrap().current(), None);
}

// O sinal parte da entrada na leitura, não da criação da thread.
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

// A quantidade retida no pipe varia entre versões do FFmpeg. Consumir o
// que chegar e pedir a limpeza só com uma leitura pendente e o replay aberto.
fn clear_while_reading(
    voice: &mut VoiceConsumer,
    id: GuildId,
    exec: &mut PcmExecutor,
    reader: &SourceHandle,
    entered: &mpsc::Receiver<()>,
    prefix: usize,
) -> ClearReceipt {
    for i in 0..=prefix {
        let grace = if i == 0 && prefix > 0 {
            LIMIT
        } else {
            Duration::from_millis(100)
        };
        let (read, done) = mpsc::channel();
        let (clear, result) = mpsc::channel();
        let receipt = thread::scope(|scope| {
            scope.spawn(|| {
                exec.read();
                read.send(()).unwrap();
            });
            if entered.recv_timeout(LIMIT).is_err() {
                reader.cancel();
                panic!("o executor não chamou a fonte");
            }
            if done.recv_timeout(grace).is_ok() {
                return None;
            }
            let start = Instant::now();
            scope.spawn(|| clear.send(voice.clear(id, "c2")).unwrap());
            let cut = result.recv_timeout(LIMIT);
            let woke = done.recv_timeout(LIMIT.saturating_sub(start.elapsed()));
            if cut.is_err() || woke.is_err() {
                // Só no caminho de falha. O escopo junta as duas threads.
                reader.cancel();
                panic!("a limpeza não desbloqueou o pipe em {LIMIT:?}");
            }
            let (receipt, changed) = cut.unwrap().unwrap();
            assert!(changed);
            eprintln!(
                "pipe aberto, {i} quadros entregues de {prefix} enviados, limpeza e leitura em {:?}",
                start.elapsed()
            );
            Some(receipt)
        });
        if let Some(cut) = receipt {
            return cut;
        }
        accept(exec, voice, i);
    }
    panic!("saída além dos bytes disponíveis");
}

#[test]
fn clear_wakes_a_blocked_reservation_or_playback_without_closing_the_shared_replay() {
    for prefix in [0, 64] {
        let (mut voice, id) = setup();
        let replay = buffer();
        let reader = spawn(replay.clone());
        let other = spawn(replay.clone());
        let (entered, calls) = mpsc::channel();
        let observed = Arc::new(Observed {
            reader: reader.clone(),
            entered,
        });
        let r = reserve(&mut voice, id, 1);
        let mut exec = voice
            .prepare_pcm(r, playback(id, 1), observed, None)
            .unwrap();
        for i in 0..prefix {
            replay.append(&sample(i)).unwrap();
        }
        let cut = clear_while_reading(&mut voice, id, &mut exec, &reader, &calls, prefix);
        let active = prefix != 0;
        assert_eq!(exec.frames() > 0, active);
        assert_eq!(cut.confirmed, !active);
        assert_eq!(cut.target, active.then(|| playback(id, 1)));
        assert!(reader.cancelled() && reader.reaped());
        assert!(!other.cancelled());
        assert!(!replay.snapshot().closed && !replay.snapshot().ended);
        assert!(exec.confirm(&mut voice, "c2").is_err());
        end(&mut exec, &mut voice, Terminal::Cancelled);
        if active {
            assert_eq!(voice.queue(id).unwrap().current(), Some(1));
            assert!(!voice.release_idle(id));
            let (proof, changed) = exec.confirm(&mut voice, "c2").unwrap();
            assert!(changed && proof.confirmed);
            assert_eq!(proof.outcome, Some(Terminal::Cancelled));
        } else {
            assert_eq!(cut.discarded, [1]);
        }
        assert_eq!(voice.queue(id).unwrap().current(), None);
        // O segundo leitor já estava ligado ao mesmo produtor. Ele recebe
        // tanto os dados anteriores ao corte quanto um quadro novo.
        replay.append(&sample(prefix)).unwrap();
        replay.finish(None);
        let mut next = prepare(&mut voice, id, 3, &other, Some(prefix + 1));
        for i in 0..=prefix {
            next.read();
            accept(&mut next, &mut voice, i);
        }
        end(&mut next, &mut voice, Terminal::Completed);
        assert!(other.reaped() && !other.cancelled());
        assert_eq!(other.snapshot().input_bytes, ((prefix + 1) * 3840) as u64);
    }
}
