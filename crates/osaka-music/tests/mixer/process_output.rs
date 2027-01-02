//! Drive a real worker over its control pipes. Only the child writes PCM.
//! The five unity-gain cases use the same independent oracle as hybrid.rs.
#![forbid(unsafe_code)]

#[path = "process_recovery/child.rs"]
pub mod child;
pub mod support;

use child::Session;
use osaka_music::{
    history::Track,
    mixer::{Mixer, Overlay, PcmFrame, FRAME_BYTES, FRAME_MS},
    protocol::{Action, Command, Outcome, Receipt},
    worker::control::{Error, Operation, Request},
    worker_mixer::Audio,
};
use serde_json::Value;
use std::{
    fs::{self, File},
    io::{BufRead, BufReader, Read},
    path::PathBuf,
    process,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};
use support::{command, music, pcm, verify, FRAMES, SCOPE};

struct Capture(PathBuf);

impl Drop for Capture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

impl Capture {
    fn open(&self, ext: &str) -> File {
        File::open(self.0.join(format!("capture/41-42.{ext}"))).unwrap()
    }

    fn check(&self, count: u64, mut check: impl FnMut(u64, &PcmFrame, &Value)) {
        let audio = self.open("pcm");
        assert_eq!(audio.metadata().unwrap().len(), count * FRAME_BYTES as u64);
        let mut stream = BufReader::new(audio);
        let mut rows = BufReader::new(self.open("jsonl")).lines();
        let mut bytes = [0; FRAME_BYTES];
        for i in 0..count {
            stream.read_exact(&mut bytes).unwrap();
            let row = rows.next().expect("missing timing").unwrap();
            check(i, &bytes, &serde_json::from_str(&row).unwrap());
        }
        assert!(rows.next().is_none(), "extra timing");
    }
}

struct Run {
    child: Session,
    files: Capture,
}

fn request(id: &str, action: Operation) -> Request {
    let play = command();
    Request {
        scope: SCOPE,
        origin: play.origin,
        command_id: id.into(),
        deadline_ms: play.deadline_ms,
        action,
    }
}

fn cancel() -> Operation {
    Operation::Cancel(Command {
        command_id: "cut".into(),
        action: Action::Cancel,
        ..command()
    })
}

fn enqueue(id: &str) -> Operation {
    Operation::Enqueue {
        track: Track::new(id, "synthetic", 12),
        voice_channel_id: 11,
    }
}

impl Run {
    fn start(args: &[&str]) -> Self {
        let nonce = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = std::env::temp_dir().join(format!("worker-{}-{nonce}", process::id()));
        fs::create_dir(&dir).unwrap();
        let files = Capture(dir);
        let child = Session::spawn(
            process::Command::new(env!("MIXER_WORKER"))
                .args(["--generation", "7", "--state"])
                .arg(files.0.join("state"))
                .arg("--capture")
                .arg(files.0.join("capture"))
                .args(args),
        );
        Self { child, files }
    }

    fn send(&self, tick: u64, id: &str, action: Operation) -> Value {
        let response = self.child.exchange(&request(id, action), tick * FRAME_MS);
        assert_eq!(response["ok"], true, "{id} at {tick}: {response}");
        response
    }

    fn receipt(&self, tick: u64, frames: u64, outcome: Outcome) {
        let play = command();
        let query = Command {
            command_id: "query".into(),
            action: Action::Query {
                target_command_id: play.command_id.clone(),
            },
            ..play.clone()
        };
        let reply = self.send(tick, "query", Operation::Query(query));
        assert_eq!(reply["fresh"], false);
        assert_eq!(reply["frames"], frames);
        let proof: Receipt = serde_json::from_value(reply["receipt"].clone()).unwrap();
        assert!(proof.matches(&play));
        assert_eq!(proof.outcome, outcome);
        assert_eq!(proof.first_frame_observed, Some(frames > 0));
    }
}

fn track(value: &Value, id: &str, cursor: u64, queued: u64, history: u64) {
    assert_eq!(value["queue_item_id"], id, "{value}");
    assert_eq!(value["position_ms"], cursor * FRAME_MS);
    assert_eq!(value["queue_size"], queued);
    assert_eq!(value["history_size"], history);
}

fn reference(run: &Run, stop: u64) {
    for tick in (0..=FRAMES).step_by(100) {
        let state = run.send(tick, "status", Operation::Status);
        track(&state, "track", tick, 0, 0);
        assert!(state["controls"].as_u64().unwrap() <= 3);
        if tick != stop || stop == FRAMES {
            continue;
        }
        if stop == 1500 {
            // Lose a reply while the child stays alive. Reconcile on that
            // same process by the play ID, without retrying either action.
            let result = request("cut", cancel()).send_at(
                &mut |bytes: &[u8]| {
                    drop(run.child.round_trip(bytes));
                    Err(Error::LostReply)
                },
                tick * FRAME_MS,
            );
            assert_eq!(result, Err(Error::LostReply));
        } else {
            assert_eq!(run.send(tick, "cut", cancel())["fresh"], true);
        }
        run.receipt(tick + 1, stop, Outcome::Cancelled);
    }
}

fn compare(stop: u64, paced: bool) {
    let mut run = if paced {
        Run::start(&["--start-ms", "400", "--limit", "1800"])
    } else {
        Run::start(&["--manual"])
    };
    track(&run.send(0, "track", enqueue("track")), "track", 0, 0, 0);
    assert_eq!(
        run.send(0, "play", Operation::Tts(command()))["fresh"],
        true
    );
    if paced {
        measure_child(&run);
    } else {
        reference(&run, stop);
    }
    let outcome = if stop == FRAMES {
        Outcome::Completed
    } else {
        Outcome::Cancelled
    };
    run.receipt(if paced { 0 } else { FRAMES }, stop, outcome);
    run.child.shutdown();

    let mut clock = Clock::default();
    run.files.check(FRAMES, |i, bytes, row| {
        verify(Audio::Pcm(bytes), i as i16, i < stop);
        assert_eq!(row["speech"], i < stop);
        assert_eq!(row["queue"], 0);
        if paced {
            clock.record(i, row);
        }
    });
    eprintln!(
        "music {FRAMES}, speech {stop}, {outcome:?}, waiting max=0, {} matching bytes",
        FRAMES * FRAME_BYTES as u64
    );
    if paced {
        clock.report();
    }
}

// Compare the non-unity path to the existing in-process DSP. The caller
// supplies each source's own cursor, not the output-file frame number.
fn gain(mixer: &mut Mixer, track: u64, speech: Option<u64>, actual: &PcmFrame) {
    let signal = music(track as i16);
    let voice = speech.filter(|&n| n < FRAMES).map(|n| {
        let i = n as i16;
        pcm(|j| (1 + i + j, -(18 + 3 * i + 7 * j)))
    });
    let layer = speech.map(|_| Overlay::new(voice.as_ref().map_or(&[], |v| v.as_slice()), 1.0));
    let expected = mixer.mix(Some(&signal), layer.as_slice()).unwrap();
    if let Some(j) = actual.iter().zip(expected).position(|(&a, b)| a != b) {
        panic!(
            "track {track}, speech {speech:?}, byte {j}: {} vs {}",
            actual[j], expected[j]
        );
    }
}

// Independent checkpoints from AgentMixedAudioSource.read() with audioop.
// In particular, the first pair after cancellation differs from an EOF.
fn first_pair(bytes: &PcmFrame) -> (i16, i16) {
    (
        i16::from_le_bytes([bytes[0], bytes[1]]),
        i16::from_le_bytes([bytes[2], bytes[3]]),
    )
}

// Unlike a cancellation, a clean speech EOF still reduces the music on
// the read that observes it. Verify the recovery ramp on the same track.
fn natural_end() {
    let mut r = Run::start(&["--manual", "--duck", "0.25"]);
    r.send(0, "track", enqueue("track"));
    r.send(0, "play", Operation::Tts(command()));
    for tick in (100..=FRAMES).step_by(100) {
        track(
            &r.send(tick, "status", Operation::Status),
            "track",
            tick,
            0,
            0,
        );
    }
    r.receipt(FRAMES + 42, FRAMES, Outcome::Completed);
    r.child.shutdown();
    let mut mixer = Mixer::new(1.0, 0.25);
    r.files.check(FRAMES + 42, |i, bytes, row| {
        assert_eq!(row["speech"], i < FRAMES);
        gain(&mut mixer, i, (i <= FRAMES).then_some(i), bytes);
        if i == FRAMES {
            assert_eq!(first_pair(bytes), (1150, -250));
        }
        if i == FRAMES + 1 {
            assert_eq!(first_pair(bytes), (1294, -282));
        }
        if i >= FRAMES + 40 {
            verify(Audio::Pcm(bytes), i as i16, false);
        }
    });
    eprintln!(
        "natural EOF: {} frames including music recovery",
        FRAMES + 42
    );
}

fn transitions() {
    let mut r = Run::start(&["--manual", "--duck", "0.25"]);
    let a = r.send(0, "a", enqueue("a"));
    for id in ["b", "c", "d", "e"] {
        r.send(0, id, enqueue(id));
    }
    let rejected = r.child.exchange(&request("f", enqueue("f")), 0);
    assert_eq!(rejected["ok"], false);
    assert_eq!(rejected["status"], "busy");
    track(&r.send(0, "status", Operation::Status), "a", 0, 4, 0);
    r.send(10, "quiet", Operation::Volume(75));
    r.send(40, "play", Operation::Tts(command()));
    r.send(100, "cut", cancel());
    r.receipt(101, 60, Outcome::Cancelled);
    r.send(130, "loud", Operation::Volume(100));
    track(&r.send(200, "next", Operation::Skip), "b", 0, 3, 1);
    assert_eq!(r.send(200, "next", Operation::Skip)["fresh"], false);
    track(&r.send(206, "status", Operation::Status), "b", 6, 3, 1);
    let back = r.send(206, "back", Operation::Previous);
    track(&back, "a", 0, 4, 0);
    assert_ne!(back["token"], a["token"]);
    assert_eq!(r.send(211, "pause", Operation::Pause)["paused"], true);
    track(&r.send(216, "resume", Operation::Resume), "a", 5, 4, 0);
    track(&r.send(217, "second", Operation::Skip), "b", 0, 3, 1);
    track(&r.send(218, "third", Operation::Skip), "c", 0, 2, 2);
    let idle = r.send(220, "stop", Operation::Stop);
    assert_eq!(idle["status"], "idle");
    assert_eq!(idle["queue_size"], 0);
    assert_eq!(idle["history_size"], 0);
    r.child.shutdown();

    let mut mixer = Mixer::new(1.0, 0.25);
    // Five paused ticks produce no output or cursor advance.
    r.files.check(215, |i, actual, row| {
        let (index, queued) = match i {
            0..200 => (i, 4),
            200..206 => (i - 200, 3),
            206..212 => (i - 206, 4),
            212 => (0, 3),
            _ => (i - 213, 2),
        };
        if i == 10 {
            mixer.set_music_volume(0.75);
        }
        if i == 130 {
            mixer.set_music_volume(1.0);
        }
        let speech = (40..100).contains(&i).then(|| i - 40);
        gain(&mut mixer, index, speech, actual);
        assert_eq!(row["queue"], queued);
        assert_eq!(row["speech"], speech.is_some());
        if i == 80 {
            assert_eq!(first_pair(actual), (258, -326));
        }
        if i == 100 {
            assert_eq!(first_pair(actual), (253, -211));
        }
        if i >= 199 {
            verify(Audio::Pcm(actual), index as i16, false);
        }
    });
    eprintln!("transitions: 215 frames, queue max=4, fifth refused, history max=2, both reset");
}

// Sample the child only. Linux stat fields 14 and 15 cover all its threads.
fn resources(pid: u32) -> Option<(u64, u64, u64)> {
    let status = fs::read_to_string(format!("/proc/{pid}/status")).ok()?;
    let stat = fs::read_to_string(format!("/proc/{pid}/stat")).ok()?;
    let mut fields = stat.rsplit_once(')')?.1.split_whitespace().skip(11);
    let ticks = fields.next()?.parse::<u64>().ok()? + fields.next()?.parse::<u64>().ok()?;
    let kib = |key: &str| -> Option<u64> {
        status
            .lines()
            .find(|s| s.starts_with(key))?
            .split_whitespace()
            .nth(1)?
            .parse()
            .ok()
    };
    Some((ticks, kib("VmRSS:")?, kib("VmHWM:")?))
}

fn measure_child(run: &Run) {
    let pid = run.child.id();
    let before = resources(pid);
    let started = Instant::now();
    let mut last = 0;
    loop {
        let state = run.send(0, "status", Operation::Status);
        let position = state["position_ms"].as_u64().unwrap();
        assert_eq!(position % FRAME_MS, 0);
        assert!((last..=FRAMES * FRAME_MS).contains(&position));
        assert_eq!(state["controls"], 2);
        track(&state, "track", position / FRAME_MS, 0, 0);
        if position == FRAMES * FRAME_MS {
            break;
        }
        last = position;
        assert!(
            started.elapsed() < Duration::from_secs(50),
            "stalled at {last} ms"
        );
        std::thread::sleep(Duration::from_millis(200));
    }
    let elapsed = started.elapsed();
    let after = resources(pid);
    let hz = process::Command::new("getconf")
        .arg("CLK_TCK")
        .output()
        .ok()
        .and_then(|out| {
            String::from_utf8(out.stdout)
                .ok()?
                .trim()
                .parse::<f64>()
                .ok()
        });
    if let (Some((t0, rss0, _)), Some((t1, rss1, peak)), Some(hz)) = (before, after, hz) {
        let cpu = (t1 - t0) as f64 / hz;
        eprintln!("child window {elapsed:?}, CPU {:.1} ms ({:.2}% of one core, {hz} Hz), RSS {rss0} -> {rss1} KiB, peak {peak} KiB",
            cpu * 1000.0, cpu * 100.0 / elapsed.as_secs_f64());
    } else {
        eprintln!("child window {elapsed:?}, CPU/RSS unavailable (need Linux procfs and getconf)");
    }
}

#[derive(Default)]
struct Clock {
    previous: Option<u64>,
    intervals: Vec<u64>,
    delays: Vec<u64>,
}

impl Clock {
    fn record(&mut self, i: u64, row: &Value) {
        let at = row["at_us"].as_u64().unwrap();
        let due = row["due_us"].as_u64().unwrap();
        assert_eq!(due, 400_000 + i * FRAME_MS * 1000);
        assert!(at >= due, "early frame {i}: {at} < {due}");
        if let Some(previous) = self.previous.replace(at) {
            self.intervals.push(at.checked_sub(previous).unwrap());
        }
        self.delays.push(at - due);
    }

    fn report(mut self) {
        let late = self.delays.iter().filter(|&&d| d > FRAME_MS * 1000).count();
        eprintln!("{late}/{FRAMES} frames finished after the next deadline");
        for (name, values) in [
            ("interval", &mut self.intervals),
            ("delay", &mut self.delays),
        ] {
            values.sort_unstable();
            let pct = |p: usize| values[(p * values.len()).div_ceil(100) - 1];
            eprintln!(
                "{name} us: p50={} p95={} max={}",
                pct(50),
                pct(95),
                pct(100)
            );
        }
    }
}

#[test]
fn process_output() {
    if std::env::var("OSAKA_PACED").as_deref() == Ok("1") {
        compare(FRAMES, true);
    } else {
        for stop in [0, 600, 1500, 1700, FRAMES] {
            compare(stop, false);
        }
        transitions();
        natural_end();
    }
}
