//! Read the coordination team's synthetic v1 voice.json on stdin. Writes
//! and reservations are stimuli for the voice boundary. This is neither
//! a persistent store nor a second implementation of the production queue.

use osaka_music::{
    admission::{Admission, QueueState},
    compatibility::Wire,
    history::Track,
    playback::{Decision, Playback},
    protocol::{Action, Command, Origin, Outcome, Receipt, Scope},
};
use osaka_store::{GuildDocument, GuildId, Store};
use serde::Deserialize;
use serde_json::{json, Map, Value};
use std::{
    collections::{BTreeMap, HashMap, HashSet},
    io,
};

#[derive(Deserialize)]
struct Suite {
    version: u32,
    guild_id: String,
    control_guild_id: String,
    initial: Map<String, Value>,
    cases: Vec<Case>,
}

#[derive(Deserialize)]
struct Case {
    id: String,
    #[serde(default)]
    initial_overrides: Map<String, Value>,
    events: Vec<Value>,
    expect: Map<String, Value>,
}

fn string<'a>(obj: &'a Value, key: &str) -> &'a str {
    obj[key]
        .as_str()
        .unwrap_or_else(|| panic!("expected string {key} in {obj}"))
}

fn number(obj: &Value, key: &str) -> u64 {
    obj[key]
        .as_u64()
        .unwrap_or_else(|| panic!("expected number {key} in {obj}"))
}

fn speech(scope: Scope, origin: &Origin, item: &Value) -> Command {
    let id = string(item, "id");
    Command {
        scope,
        origin: origin.clone(),
        command_id: item["command_id"]
            .as_str()
            .map(String::from)
            .unwrap_or_else(|| format!("play-{id}")),
        tts_request_id: item["tts_request_id"]
            .as_str()
            .map(String::from)
            .unwrap_or_else(|| format!("request-{id}")),
        deadline_ms: item["deadline_ms"].as_u64().unwrap_or(90_000),
        action: Action::Play {
            text: id.into(),
            engine: "test".into(),
            voice: "test".into(),
            format: "pcm".into(),
            group: item["group"].as_str().unwrap_or(id).into(),
            part: 1,
        },
    }
}

fn completed(cmd: &Command) -> Receipt {
    Receipt {
        scope: cmd.scope,
        command_id: cmd.command_id.clone(),
        tts_request_id: cmd.tts_request_id.clone(),
        worker_id: cmd.origin.worker_id.clone(),
        generation: cmd.origin.generation,
        first_frame_observed: Some(true),
        partial_playback: false,
        outcome: Outcome::Completed,
        ok: true,
    }
}

fn admission(item: &Value, queue: QueueState) -> Admission {
    Admission {
        token: Some(number(item, "token")),
        revision: number(item, "admission_revision"),
        generation: item["queue_generation"]
            .as_u64()
            .unwrap_or(queue.generation),
    }
}

// Writes describe the synthetic source. The mixer only consumes its state on
// a valid observation, admission or first frame. A partial read cannot borrow
// the cut from the writer, even when the trace contains the entire history.
#[derive(Default)]
struct Panel<'a> {
    store: Store,
    writes: BTreeMap<u64, (&'a str, Option<bool>)>,
}

impl Panel<'_> {
    fn ready(&self, guild: GuildId) -> Option<&GuildDocument> {
        let doc = self.store.voice(guild).ok()?;
        // A gap in the writer log can hide an intervening cut. Retain the
        // reservation until either a full read or the missing writes arrive.
        self.writes
            .last_key_value()
            .is_none_or(|(&rev, _)| rev <= doc.dashboard_revision)
            .then_some(doc)
    }

    // A read can bridge gaps, but it cannot contradict a known TTS write.
    // A repeated "off" may carry an earlier cut, provided it follows the
    // last known "on". Leave malformed markers for the Store to suspend.
    fn covers_writes(&self, guild: GuildId, event: &Value) -> bool {
        let Some(old) = self.store.get(guild) else {
            return true;
        };
        let cut = event["tts_last_disabled_revision"].as_u64();
        let revision = number(event, "dashboard_revision");
        if revision <= old.dashboard_revision {
            return true;
        }
        let stamp = event["dashboard_section_revisions"]["tts"].as_u64();
        let mut last_on = old.tts_enabled.then_some(old.dashboard_revision);
        for (&rev, &(_, enabled)) in self.writes.range(old.dashboard_revision + 1..=revision) {
            let Some(on) = enabled else { continue };
            if stamp.is_none_or(|tts| tts < rev)
                || (stamp == Some(rev) && event["tts_enabled"] != on)
                || (!on && last_on.zip(cut).is_some_and(|(r, mark)| mark <= r))
            {
                return false;
            }
            if on {
                last_on = Some(rev);
            }
        }
        true
    }

    // Only a contiguous writer log proves a transition. A later birthday edit
    // must wait for the missing TTS revision instead of manufacturing a zero.
    fn project(&mut self, guild: GuildId, through: u64) {
        let Some(current) = self.store.get(guild) else {
            return;
        };
        if self
            .writes
            .last_key_value()
            .is_none_or(|(&rev, _)| rev <= current.dashboard_revision)
        {
            return;
        }
        let mut doc = current.clone();
        while let Some(rev) = doc
            .dashboard_revision
            .checked_add(1)
            .filter(|r| *r <= through)
        {
            let Some(&(section, enabled)) = self.writes.get(&rev) else {
                break;
            };
            doc = doc
                .advance(doc.dashboard_revision, section, enabled)
                .unwrap();
        }
        // A partial read may still require a newer or more complete revision.
        if doc.dashboard_revision != current.dashboard_revision && self.store.observe(doc).is_err()
        {
            assert!(self.store.voice(guild).is_err());
        }
    }

    fn observe(&mut self, guild: GuildId, event: &Value) -> Option<&GuildDocument> {
        self.project(guild, number(event, "dashboard_revision"));
        if !self.covers_writes(guild, event) {
            return None;
        }
        self.read(guild, event.as_object().unwrap().clone())
    }

    fn read(&mut self, guild: GuildId, mut fields: Map<String, Value>) -> Option<&GuildDocument> {
        let revision = fields["dashboard_revision"].as_u64().unwrap();
        fields.entry("guild_id").or_insert_with(|| json!(guild));
        // A stamped first image must prove the cut too. Only an unstamped
        // legacy baseline can default to zero.
        if fields
            .get("dashboard_section_revisions")
            .and_then(|s| s["tts"].as_u64())
            .is_some_and(|rev| rev > 0)
        {
            fields
                .entry("tts_last_disabled_revision")
                .or_insert(Value::Null);
        }
        self.store
            .observe_records(guild, [Value::Object(fields)])
            .ok()?;
        self.store
            .voice(guild)
            .ok()
            .filter(|doc| doc.dashboard_revision == revision)
    }
}

#[derive(Default)]
struct Reservations<'a> {
    current: QueueState,
    pending: Vec<(&'a Value, Admission)>,
    discarded: Vec<&'a str>,
}

impl Reservations<'_> {
    fn apply(&mut self, doc: &GuildDocument, state: &mut Playback, scope: Scope) {
        self.current.revision = doc.dashboard_revision;
        self.current.enabled = doc.tts_enabled;
        self.current.last_disabled = doc.tts_last_disabled_revision;
        // A panel cut never revokes a source already consumed by the mixer.
        state.observe_queue(scope, self.current).unwrap();
        self.prune();
    }

    fn prune(&mut self) {
        self.pending.retain(|(item, stamp)| {
            if stamp.revision < self.current.last_disabled
                || stamp.generation != self.current.generation
            {
                self.discarded.push(string(item, "id"));
                false
            } else {
                true
            }
        });
    }
}

fn replay(suite: &Suite, case: &Case) -> Value {
    let mut initial = suite.initial.clone();
    initial.extend(case.initial_overrides.clone());
    let session = &initial["session"];
    let origin: Origin = serde_json::from_value(session.clone()).unwrap();
    let guild: GuildId = suite.guild_id.parse().unwrap();
    let scope = Scope {
        bot_id: string(session, "bot_id").parse().unwrap(),
        guild_id: guild.get(),
    };
    let mut state = Playback::default();
    assert!(state.claim(scope, origin.clone()));
    let music = state.music_mut(scope, &origin).unwrap();
    assert_eq!(initial["music"]["state"], "playing");
    assert!(music.enqueue(Track::new(
        string(&initial["music"], "queue_item_id"),
        "test",
        1
    )));

    // Use identical command and request IDs in the control guild.
    let control_scope = Scope {
        guild_id: suite.control_guild_id.parse().unwrap(),
        ..scope
    };
    assert_ne!(scope, control_scope);
    // A worker restart affects every session on that worker. Use a separate
    // phone only for that case so the control is genuinely out of scope.
    let mut control_owner = origin.clone();
    if case.events.iter().any(|e| e["event"] == "restart_executor") {
        control_owner.worker_id = "control".into();
    }
    let control = speech(control_scope, &control_owner, &suite.initial["playing"]);
    assert!(state.claim(control_scope, control_owner));
    assert_eq!(state.submit(&control, 0), Ok(Decision::Accepted));
    assert_eq!(state.first_frame(&control, 0), Ok(true));

    let mut panel = Panel::default();
    let mut queue = Reservations::default();
    queue.current.generation = initial["queue_generation"].as_u64().unwrap();
    let baseline = initial["dashboard_revision"].as_u64().unwrap();
    if let Some(doc) = panel.read(guild, initial.clone()) {
        queue.apply(doc, &mut state, scope);
    }
    let mut plays = HashMap::new();
    for item in std::iter::once(&initial["reserved"])
        .filter(|p| !p.is_null())
        .chain(initial["pending"].as_array().unwrap())
    {
        queue.pending.push((item, admission(item, queue.current)));
    }
    queue.prune();
    let mut prepared = HashSet::new();
    let mut finished = vec![];
    let mut cancel: Option<Command> = None;
    let mut effects = HashMap::new();
    let mut observed = HashSet::new();
    let initial_play = &initial["playing"];
    if !initial_play.is_null() {
        let play = speech(scope, &origin, initial_play);
        assert_eq!(state.submit(&play, 0), Ok(Decision::Accepted));
        if initial_play["first_frame_observed"] == true {
            assert_eq!(state.first_frame(&play, 0), Ok(true));
        }
        plays.insert(string(initial_play, "id"), play);
    }
    let mut events: Vec<_> = case.events.iter().collect();
    events.sort_by_key(|e| (number(e, "at_ms"), number(e, "seq")));
    let mut now = 0;
    for e in events {
        now = number(e, "at_ms");
        let event = string(e, "event");
        let target = e
            .get("guild_id")
            .map(|id| serde_json::from_value(id.clone()).unwrap())
            .unwrap_or(guild);
        if target != guild {
            assert_eq!(target.get(), control_scope.guild_id);
            assert!(matches!(event, "observe" | "write"));
        }
        if matches!(event, "admit" | "try_first_frame" | "delayed_play") {
            if let Some(doc) = panel.ready(guild) {
                queue.apply(doc, &mut state, scope);
            }
        }
        match event {
            "write" if target != guild => {}
            "write" => {
                let section = string(e, "section");
                let rev = number(e, "revision");
                if rev > queue.current.revision {
                    let enabled = (section == "tts").then(|| e["enabled"].as_bool().unwrap());
                    panel.writes.entry(rev).or_insert((section, enabled));
                    if panel.store.voice(guild).is_ok() {
                        panel.project(guild, u64::MAX);
                    }
                }
            }
            "redeliver" | "lost_receipt" => {
                // Replaying an observed section receipt never repeats its effect.
                assert!(
                    observed.contains(&(string(e, "section").to_owned(), number(e, "revision")))
                );
            }
            "observe" if target != guild => {
                panel.read(target, e.as_object().unwrap().clone());
            }
            "observe" => {
                if let Some(doc) = panel.observe(guild, e) {
                    for (name, &version) in &doc.dashboard_section_revisions {
                        if version > baseline && observed.insert((name.clone(), version)) {
                            *effects.entry(name.clone()).or_insert(0u32) += 1;
                        }
                    }
                    queue.apply(doc, &mut state, scope);
                    panel.project(guild, u64::MAX);
                }
            }
            // Preserve the reservation and any preparation already received.
            // A repair authorizes a future attempt, never a retroactive start.
            "admit" | "try_first_frame" if panel.ready(guild).is_none() => {}
            "admit" => {
                let stamp = admission(e, queue.current);
                assert!(queue.current.permits(stamp));
                queue.pending.push((e, stamp));
            }
            "prepared" => {
                let token = number(e, "token");
                if queue.pending.iter().any(|(_, a)| a.token == Some(token)) {
                    prepared.insert(token);
                }
            }
            "try_first_frame" => {
                let id = string(e, "id");
                if let Some(index) = queue.pending.iter().position(|(p, _)| {
                    string(p, "id") == id && prepared.contains(&number(p, "token"))
                }) {
                    let (item, stamp) = queue.pending.remove(index);
                    let play = speech(scope, &origin, item);
                    assert_eq!(
                        state.submit_via(&play, Wire::Current, Some(stamp), now),
                        Ok(Decision::Accepted)
                    );
                    state.synthesized(&play, "test", now).unwrap();
                    assert_eq!(
                        state.consume_reserved(&play, stamp, queue.current, now),
                        Ok(true)
                    );
                    plays.insert(id, play);
                }
            }
            "finished" => {
                let id = string(e, "id");
                let play = &plays[id];
                assert_eq!(state.active(scope), Some(play.tts_request_id.as_str()));
                assert_eq!(state.starts(play), 1);
                if initial_play["id"] == id {
                    assert_eq!(now, number(initial_play, "duration_ms"));
                }
                state.report(play, completed(play)).unwrap();
                finished.push(id);
            }
            "bind_worker" => assert!(state.bind(scope, string(e, "worker_id").into())),
            "clear" | "cancel_tts" => {
                if event == "clear" {
                    queue.current.generation += 1;
                    queue.prune();
                }
                let cmd = Command {
                    scope,
                    origin: state.owner(scope).unwrap().clone(),
                    command_id: string(e, "command_id").into(),
                    tts_request_id: string(e, "tts_request_id").into(),
                    action: Action::Cancel,
                    deadline_ms: 90_000,
                };
                assert_eq!(state.submit(&cmd, now), Ok(Decision::Accepted));
                cancel = Some(cmd);
            }
            "cancel_confirmed" => {
                let cmd = cancel.as_ref().unwrap();
                assert_eq!(cmd.command_id, string(e, "command_id"));
                state.confirm_cancel(cmd).unwrap();
            }
            "lost_response" => {
                let play = &plays["A"];
                assert_eq!(play.command_id, string(e, "command_id"));
                state.lose_response(play).unwrap();
            }
            "music_finished" => {
                let music = state.music_mut(scope, &origin).unwrap();
                assert_eq!(
                    music.current().unwrap().queue_item_id,
                    string(e, "queue_item_id")
                );
                assert!(music.finish(music.playback_token()));
            }
            "receipt_unavailable" => {
                let play = &plays["A"];
                assert_eq!(play.origin.worker_id, string(e, "worker_id"));
                let query = Command {
                    action: Action::Query {
                        target_command_id: play.command_id.clone(),
                    },
                    command_id: "q1".into(),
                    ..play.clone()
                };
                let reply = state.submit(&query, now).unwrap();
                assert!(matches!(reply,Decision::Replay(Some(r)) if r.outcome==Outcome::Unknown));
            }
            "restart_executor" => state.restart_worker(&origin.worker_id).unwrap(),
            "delayed_play" => {
                let play = speech(scope, &origin, e);
                if panel.ready(guild).is_some() {
                    match state.submit(&play, now).unwrap() {
                        Decision::Accepted => assert_eq!(state.first_frame(&play, now), Ok(true)),
                        Decision::Cancelled => assert!(state.first_frame(&play, now).is_err()),
                        other => panic!("unexpected {other:?}"),
                    }
                }
                plays.insert(string(e, "id"), play);
            }
            other => panic!("unhandled event {other}"),
        }
        assert_eq!(
            state.active(control_scope),
            Some(control.tts_request_id.as_str())
        );
        assert_eq!(state.receipt(&control), None);
        assert_eq!(state.starts(&control), 1);
    }
    if let Some(doc) = panel.ready(guild) {
        queue.apply(doc, &mut state, scope);
    }
    let a = &plays["A"];
    let playing = plays
        .iter()
        .find(|(_, p)| {
            state.active(scope) == Some(p.tts_request_id.as_str()) && state.receipt(p).is_none()
        })
        .map(|(id, _)| *id);
    let music = state.music(scope).unwrap().current();
    json!({
        "suspended":panel.ready(guild).is_none(),
        "revision":panel.store.get(guild).map(|_| queue.current.revision),
        "cut":panel.store.get(guild).map(|_| queue.current.last_disabled),
        "section_effects":effects,"writes":panel.writes.len(),
        "next":queue.pending.first().map(|(p,_)|string(p,"id")),
        "discarded_once":queue.discarded,"finished_once":finished,
        "queue_generation":queue.current.generation,"playing":playing,
        "music":if music.is_some() {"playing"} else {"idle"},
        "starts_A":state.starts(a),"starts_B":plays.get("B").map_or(0,|b|state.starts(b)),
        "cancel_target":cancel.map(|c|c.origin.worker_id),
        "outcome_A":state.receipt(a).map(|r|r.outcome),"retry":state.can_retry(a,now),
    })
}

fn main() {
    let suite: Suite = serde_json::from_reader(io::stdin().lock()).expect("v1 voice.json on stdin");
    assert_eq!(suite.version, 1);
    let mut seen = HashSet::new();
    for case in &suite.cases {
        assert!(seen.insert(case.id.as_str()));
        let result = replay(&suite, case);
        for (field, expected) in &case.expect {
            assert_eq!(result.get(field), Some(expected), "{} / {field}", case.id);
        }
        println!("{} {result}", case.id);
    }
    for id in [
        "skip-8",
        "birthday-after-cut",
        "cut-before-frame",
        "frame-before-cut",
        "clear-12",
        "clear-34-after-rebind",
        "lost-result",
        "cancel-before-play",
    ] {
        assert!(seen.contains(id), "missing {id}");
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    // Minimal case independent of the external v1 file. This exercises the
    // JSON reader, including revision zero, rather than the mixer in isolation.
    fn trace(revision: u64, events: Value) -> Value {
        let suite: Suite = serde_json::from_value(json!({
            "version":1,"guild_id":"21","control_guild_id":"22",
            "initial":{
                "dashboard_revision":revision,"tts_enabled":true,"queue_generation":0,
                "session":{"bot_id":"5","worker_id":"w1","generation":7},
                "music":{"state":"playing","queue_item_id":"one"},
                "playing":{"id":"A","first_frame_observed":true,"duration_ms":500},
                "reserved":{"id":"B","token":2,"admission_revision":revision},
                "pending":[{"id":"C","token":3,"admission_revision":revision}]
            },
            "cases":[{"id":"reader","events":events,"expect":{}}]
        }))
        .unwrap();
        replay(&suite, &suite.cases[0])
    }

    #[test]
    fn zero_is_a_valid_admission_until_an_actual_cut() {
        let result = trace(
            0,
            json!([
                {"event":"prepared","token":2,"at_ms":1,"seq":1},
                {"event":"try_first_frame","id":"B","at_ms":500,"seq":3},
                {"event":"finished","id":"A","at_ms":500,"seq":2}
            ]),
        );
        assert_eq!(result["discarded_once"], json!([]));
        assert_eq!(result["starts_B"], 1);
        assert_eq!(result["next"], "C");
    }

    #[test]
    fn saving_disabled_twice_does_not_move_the_cut_or_duplicate_an_effect() {
        for enabled in [false, true] {
            let result = trace(
                7,
                json!([
                    {"event":"write","section":"tts","revision":8,"enabled":false,"at_ms":1,"seq":1},
                    {"event":"write","section":"tts","revision":9,"enabled":enabled,"at_ms":1,"seq":2},
                    {"event":"observe","dashboard_revision":9,"tts_enabled":enabled,"tts_last_disabled_revision":8,
                        "dashboard_section_revisions":{"tts":9},"at_ms":2,"seq":3},
                    {"event":"redeliver","revision":9,"section":"tts","at_ms":3,"seq":4}
                ]),
            );
            assert_eq!(result["cut"], 8);
            assert_eq!(result["writes"], 2);
            assert_eq!(result["section_effects"], json!({"tts":1}));
            assert_eq!(result["discarded_once"], json!(["B", "C"]));
            assert_eq!(result["playing"], "A");
            assert_eq!(result["music"], "playing");
        }
    }
}

#[cfg(test)]
#[path = "compare_music/cut.rs"]
mod cut;
