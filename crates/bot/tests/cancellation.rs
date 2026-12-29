//! #46. Relógio e executor locais, com a mesma fila usada por bot --replay.
use bot::Replay;
use serde_json::{json, Value};

#[path = "cancellation/adversarial.rs"]
mod adversarial;
#[path = "cancellation/cli.rs"]
mod cli;

const GUILD: &str = "123456789012345678";
const CONTROL: &str = "123456789012345679";
const END: u64 = 36_000;
const A: u64 = 1;
const B: u64 = 2;
const C: u64 = 3;
const D: u64 = 4;

fn step(lab: &mut Replay, guild: &str, mut request: Value) -> Value {
    request["guild_id"] = json!(guild);
    let reply = lab.step(request).unwrap();
    assert_eq!(reply["guild_id"], guild);
    reply
}

fn observe(guild: &str, revision: u64, enabled: bool, cut: u64) -> Value {
    json!({"op":"observe", "records":[{
        "type":"guild", "guild_id":guild, "dashboard_revision":revision,
        "dashboard_changed_sections":["tts"], "dashboard_section_revisions":{"tts":revision},
        "tts_enabled":enabled, "tts_last_disabled_revision":cut
    }]})
}

fn admit(tokens: &[u64]) -> Value {
    let entries: Vec<_> = tokens
        .iter()
        .map(|&token| {
            let group = token.to_string();
            let signature = if matches!(token, B | D) {
                "same"
            } else {
                &group
            };
            json!({"token":token, "group":group, "signature":signature})
        })
        .collect();
    json!({"op":"admit", "entries":entries})
}

fn action(op: &str, token: u64) -> Value {
    json!({"op":op, "token":token})
}

fn start(lab: &mut Replay, guild: &str, play: &Value) -> Value {
    let mut accept = |request| {
        let reply = step(lab, guild, request);
        assert_eq!(reply["ok"], true, "{reply}");
        reply
    };
    accept(observe(guild, 7, true, 0));
    accept(admit(&[A, B, C]));
    assert_eq!(accept(json!({"op":"reserve"}))["result"]["token"], A);
    accept(action("prepared", A));
    let frame = accept(json!({"op":"first_frame","token":A,"play":play}));
    assert_eq!(frame["state"]["playing"], A);
    let reserved = accept(json!({"op":"reserve"}));
    assert_eq!(reserved["state"]["reserved"], B);
    assert_eq!(reserved["state"]["playing"], A);
    assert_eq!(reserved["state"]["generation"], 0);
    reserved
}

fn session(worker: &str, generation: u64) -> Value {
    json!({"bot_id":"123456789012345680", "worker_id":worker, "generation":generation})
}

fn play(token: u64, route: &Value) -> Value {
    let command = match token {
        A => "c1",
        B => "c3",
        D => "c4",
        _ => unreachable!(),
    };
    json!({"tts_request_id":format!("f{token}"), "command_id":command, "session":route})
}

fn clear() -> Value {
    json!({"op":"clear","command_id":"c2"})
}

fn ack(target: &Value) -> Value {
    json!({"op":"ack_cancel","command_id":"c2","target":target})
}

fn proof(target: &Value, outcome: &str) -> Value {
    json!({"op":"confirm_cancel","command_id":"c2","target":target,"outcome":outcome})
}

// Cada quadro de 20 ms guarda a posição da faixa e o token de voz audível.
// O executor só recebe inícios aceitos e interrupções com alvo identificado.
struct Run {
    bot: Replay,
    control: Value,
    now: u64,
    route: Value,
    music: std::ops::Range<u64>,
    overlay: Option<Value>,
    frames: Vec<(Option<u64>, Option<u64>)>,
    starts: Vec<u64>,
    finishes: Vec<u64>,
    stops: usize,
    confirmations: usize,
}

impl Run {
    fn new() -> Self {
        let mut bot = Replay::default();
        let route = session("w1", 7);
        let first = play(A, &route);
        let control = start(&mut bot, CONTROL, &first);
        start(&mut bot, GUILD, &first);
        Self {
            bot,
            control: control["state"].clone(),
            now: 0,
            route,
            music: 0..u64::MAX,
            overlay: Some(json!({"guild_id":GUILD,"token":A,"play":first})),
            frames: Vec::new(),
            starts: vec![A],
            finishes: vec![],
            stops: 0,
            confirmations: 0,
        }
    }

    fn advance(&mut self, at_ms: u64) {
        assert!(at_ms >= self.now);
        let voice = self.overlay.as_ref().map(|t| t["token"].as_u64().unwrap());
        for _ in self.now / 20..at_ms / 20 {
            self.frames.push((self.music.next(), voice));
        }
        self.now = at_ms;
    }

    fn at(&mut self, at_ms: u64, mut request: Value) -> Value {
        self.advance(at_ms);
        if request["op"] == "first_frame" {
            request["play"] = play(request["token"].as_u64().unwrap(), &self.route);
        }
        let reply = step(&mut self.bot, GUILD, request.clone());
        if reply["ok"] == true {
            let result = &reply["result"];
            match request["op"].as_str().unwrap() {
                "first_frame" => {
                    assert!(self.overlay.is_none());
                    let token = request["token"].as_u64().unwrap();
                    self.starts.push(token);
                    self.overlay =
                        Some(json!({"guild_id":GUILD,"token":token,"play":request["play"]}));
                }
                "finish" => {
                    let token = request["token"].as_u64().unwrap();
                    assert_eq!(self.overlay.take().unwrap()["token"], token);
                    self.finishes.push(token);
                }
                "clear" if result["changed"] == true && !result["target"].is_null() => {
                    assert_eq!(self.overlay.take().unwrap(), result["target"]);
                    self.stops += 1;
                }
                "confirm_cancel" if result["changed"] == true => self.confirmations += 1,
                _ => {}
            }
        }
        reply
    }

    fn accept(&mut self, at_ms: u64, request: Value) -> Value {
        let reply = self.at(at_ms, request);
        assert_eq!(reply["ok"], true, "{at_ms} ms: {reply}");
        reply
    }

    fn ordered<const N: usize>(&mut self, mut events: [(u64, u8, Value); N]) -> [Value; N] {
        events.sort_by_key(|(at_ms, seq, _)| (*at_ms, *seq));
        events.map(|(at_ms, _, request)| self.at(at_ms, request))
    }

    fn check_mix(&mut self, speech_ms: u64, song_ms: u64, after_a: Option<u64>) {
        let unaffected = step(&mut self.bot, CONTROL, json!({"op":"status"}));
        assert_eq!(unaffected["state"], self.control);
        assert_eq!(self.frames.len() as u64, self.now / 20);
        for (index, &(music, speech)) in self.frames.iter().enumerate() {
            let i = index as u64;
            assert_eq!(music, (i < song_ms / 20).then_some(i), "quadro {i}");
            let expected = if i < speech_ms / 20 { Some(A) } else { after_a };
            assert_eq!(speech, expected, "quadro {i}");
        }
    }

    fn resume_d(&mut self) {
        let reserved = self.accept(self.now, json!({"op":"reserve"}));
        assert_eq!(reserved["result"]["token"], D);
        self.accept(self.now, action("prepared", D));
        let started = self.accept(self.now, action("first_frame", D));
        assert_eq!(started["state"]["playing"], D);
        assert_eq!(self.starts, [A, D]);
    }
}

#[test]
fn clear_at_12_or_34_seconds_interrupts_only_a_on_its_original_worker() {
    for cut_ms in [12_000, 34_000] {
        let mut run = Run::new();
        if cut_ms == 34_000 {
            run.advance(33_000);
            run.route = session("w2", 8);
        }
        let clear = run.accept(cut_ms, clear());
        let result = &clear["result"];
        let target = &result["target"];
        assert_eq!(target["play"], play(A, &session("w1", 7)));
        assert_eq!(result["command_id"], "c2");
        assert_eq!(result["changed"], true);
        assert_eq!(result["generation"], 1);
        assert_eq!(result["discarded"], json!([B, C]));
        assert_eq!(result["acknowledged"], false);
        assert_eq!(result["confirmed"], false);
        let waiting = &clear["state"];
        assert_eq!(waiting["playing"], A);
        assert_eq!(waiting["voice_ready"], false);
        assert_eq!(waiting["reserved"], Value::Null);
        assert_eq!(waiting["next"], Value::Null);

        let [received, finish, denied, done, late] = run.ordered([
            (END, 5, action("finish", A)),
            (cut_ms + 1, 4, proof(target, "cancelled")),
            (cut_ms, 3, admit(&[D])),
            (cut_ms, 2, action("finish", A)),
            (cut_ms, 1, ack(target)),
        ]);
        assert_eq!(received["result"]["acknowledged"], true);
        assert_eq!(received["result"]["confirmed"], false);
        assert_eq!(received["state"], *waiting);
        for rejected in [finish, denied] {
            assert_eq!(rejected["ok"], false);
            assert_eq!(rejected["state"], *waiting);
        }
        assert_eq!(done["result"]["confirmed"], true);
        assert_eq!(done["result"]["outcome"], "cancelled");
        assert_eq!(done["state"]["voice_ready"], true);
        assert_eq!(done["state"]["playing"], Value::Null);
        assert_eq!(done["state"]["generation"], 1);
        assert_eq!(done["state"]["discarded"], json!([B, C]));
        assert_eq!(late["ok"], false);
        assert_eq!(late["state"], done["state"]);
        assert_eq!((run.stops, run.confirmations), (1, 1));
        assert!(run.finishes.is_empty());
        run.check_mix(cut_ms, END, None);
        run.accept(END, admit(&[D]));
        run.resume_d();
        assert_eq!(run.overlay.unwrap()["play"]["session"], run.route);
    }
}

#[test]
fn lost_clear_reply_after_the_effect_never_applies_the_cut_twice() {
    let mut run = Run::new();
    // O executor já retirou A da mistura. O solicitante não recebeu a resposta.
    drop(run.accept(30_000, clear()));
    let retry = run.accept(30_001, clear());
    let target = &retry["result"]["target"];
    assert_eq!(retry["result"]["changed"], false);
    assert_eq!(target["play"], play(A, &session("w1", 7)));
    run.accept(30_002, ack(target));
    let expired = run.at(END, action("finish", A));
    assert_eq!(expired["ok"], false);
    assert_eq!(expired["state"]["playing"], A);
    assert_eq!(expired["state"]["voice_ready"], false);
    let proof = proof(target, "partial");
    let recovered = run.accept(END, proof.clone());
    assert_eq!(recovered["result"]["outcome"], "partial");
    assert_eq!(recovered["state"]["voice_ready"], true);
    assert_eq!(recovered["state"]["discarded"], json!([B, C]));
    run.accept(END, admit(&[D]));
    run.resume_d();
    let late = run.accept(END, proof);
    assert_eq!(late["result"]["changed"], false);
    assert_eq!(late["state"]["playing"], D);
    assert_eq!(late["state"]["generation"], 1);
    assert_eq!((run.stops, run.confirmations), (1, 1));
    run.check_mix(30_000, END, None);
}

#[test]
fn losing_the_play_result_does_not_replay_a_or_promote_b() {
    let mut run = Run::new();
    run.accept(100, action("prepared", B));
    // A resposta de c1 não chega. Só entregamos o término ao reconciliar.
    let pending = run.accept(30_000, json!({"op":"status"}));
    assert_eq!(pending["state"]["playing"], A);
    assert_eq!(pending["state"]["reserved"], B);
    run.advance(30_001);
    run.music = 0..0; // a faixa terminou por conta própria
    for token in [A, B] {
        let rejected = run.at(30_002, action("first_frame", token));
        assert_eq!(rejected["ok"], false);
        assert_eq!(rejected["state"], pending["state"]);
    }
    let unresolved = run.accept(END, json!({"op":"status"}));
    assert_eq!(unresolved["state"], pending["state"]);
    assert_eq!(run.starts, [A]);
    assert_eq!(run.stops, 0);
    run.check_mix(END, 30_000, None);
    run.accept(END, action("finish", A));
    run.accept(END, action("first_frame", B));
    let next = run.accept(END, json!({"op":"reserve"}));
    assert_eq!(next["result"]["token"], C);
    assert_eq!(run.starts, [A, B]);
    assert_eq!(run.finishes, [A]);
}

#[test]
fn panel_disables_only_future_audio_even_when_eight_is_skipped() {
    for (saw_eight, birthday) in [(true, false), (false, false), (false, true)] {
        let mut run = Run::new();
        if saw_eight {
            let cut = run.accept(100, observe(GUILD, 8, false, 8));
            assert_eq!(cut["state"]["playing"], A);
            assert_eq!(cut["state"]["discarded"], json!([B, C]));
            assert_eq!(run.at(101, admit(&[D]))["ok"], false);
        }
        let mut nine = observe(GUILD, 9, !birthday, 8);
        if birthday {
            nine["records"][0]["dashboard_changed_sections"] = json!(["birthday"]);
            nine["records"][0]["dashboard_section_revisions"] = json!({"tts":8,"birthday":9});
        }
        let reply = run.accept(102, nine);
        assert_eq!(
            reply["result"]["new_receipts"],
            if birthday { 2 } else { 1 }
        );
        let state = &reply["state"];
        assert_eq!(state["revision"], 9);
        assert_eq!(state["tts_revision"], if birthday { 8 } else { 9 });
        assert_eq!(state["voice_ready"], !birthday);
        assert_eq!(state["playing"], A);
        assert_eq!(state["reserved"], Value::Null);
        assert_eq!(state["discarded"], json!([B, C]));
        assert_eq!(state["generation"], 0);

        let d = run.at(103, admit(&[D])); // D e B têm a mesma assinatura
        assert_eq!(d["ok"], !birthday);
        let [late, duplicate, stale, frame] = run.ordered([
            (106, 1, observe(GUILD, 7, true, 0)),
            (105, 1, action("prepared", B)),
            (106, 2, action("first_frame", B)),
            (104, 1, action("prepared", B)),
        ]);
        assert_eq!(stale["state"], d["state"]);
        for rejected in [late, duplicate, frame] {
            assert_eq!(rejected["ok"], false);
            assert_eq!(rejected["state"], d["state"]);
        }
        let revision = if birthday || saw_eight { 8 } else { 9 };
        for op in ["deliver", "confirm", "deliver"] {
            let retry = run.accept(107, json!({"op":op,"revision":revision}));
            assert_eq!(retry["state"], d["state"]);
            if op == "deliver" {
                assert_eq!(retry["result"]["discarded_count"], 2);
            }
        }
        let end = run.accept(END, action("finish", A));
        assert_eq!(end["state"]["discarded"], json!([B, C]));
        assert_eq!(run.finishes, [A]);
        assert_eq!((run.stops, run.confirmations), (0, 0));
        run.check_mix(END, END, None);
        if birthday {
            assert_eq!(end["state"]["next"], Value::Null);
            assert_eq!(run.at(END, json!({"op":"reserve"}))["ok"], false);
        } else {
            assert_eq!(end["state"]["next"], D);
            run.resume_d();
        }
    }
}

#[test]
fn sequence_at_36_seconds_decides_if_b_was_already_audible() {
    for frame_first in [false, true] {
        let mut run = Run::new();
        let (frame_seq, cut_seq) = if frame_first { (3, 4) } else { (4, 3) };
        let [ready, finished, third, fourth] = run.ordered([
            (END, cut_seq, observe(GUILD, 8, false, 8)),
            (END, frame_seq, action("first_frame", B)),
            (END - 1, 1, action("prepared", B)),
            (END, 2, action("finish", A)),
        ]);
        let (frame, cut) = if frame_first {
            (&third, &fourth)
        } else {
            (&fourth, &third)
        };
        for reply in [&ready, &finished, cut] {
            assert_eq!(reply["ok"], true, "{reply}");
        }
        assert_eq!(frame["ok"], frame_first);
        assert_eq!(fourth["state"]["playing"], json!(frame_first.then_some(B)));
        assert_eq!(
            fourth["state"]["discarded"],
            if frame_first {
                json!([C])
            } else {
                json!([B, C])
            }
        );
        let end = run.at(38_000, action("finish", B));
        assert_eq!(end["ok"], frame_first);
        assert_eq!(run.starts, if frame_first { vec![A, B] } else { vec![A] });
        assert_eq!(run.finishes, run.starts);
        assert_eq!(run.stops, 0);
        run.check_mix(END, 38_000, frame_first.then_some(B));
    }
}

#[test]
fn no_queue_on_disable_and_no_cancellation_target_before_the_first_frame() {
    let lab = &mut Replay::default();
    for doc in [
        observe(GUILD, 7, true, 0),
        observe(GUILD, 8, false, 8),
        observe(GUILD, 9, true, 8),
    ] {
        let reply = step(lab, GUILD, doc);
        assert_eq!(reply["ok"], true);
        assert_eq!(reply["state"].get("generation"), Some(&Value::Null));
    }
    for request in [
        admit(&[A, B]),
        json!({"op":"reserve"}),
        action("prepared", A),
    ] {
        assert_eq!(step(lab, GUILD, request)["ok"], true);
    }
    let idle = step(lab, GUILD, clear());
    assert_eq!(idle["result"]["target"], Value::Null);
    assert_eq!(idle["result"]["confirmed"], true);
    assert_eq!(idle["result"]["discarded"], json!([A, B]));
    assert_eq!(idle["state"]["generation"], 1);
    let late = step(lab, GUILD, action("first_frame", A));
    assert_eq!(late["ok"], false);
    assert_eq!(late["state"], idle["state"]);
}
