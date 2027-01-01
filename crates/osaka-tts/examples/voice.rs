//! Replay the external v1 voice cases from #26. This is a test driver, not a
//! wire decoder. Unknown events/expectations must fail instead of being skipped.
use osaka_tts::{queue::Snapshot, Cancel, Comparator, Outcome, Play, Session};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet, HashMap};
use tts_policy::pending::Entry;

fn text(value: &Value) -> &str {
    value.as_str().expect("string field")
}

fn number(value: &Value) -> u64 {
    value.as_u64().expect("integer field")
}

// Keep absence distinct from a recorded zero. A legacy document without a
// per-section revision can be hydrated. A positive TTS stamp needs the marker
// on every read, including the first read and birthday-only updates.
fn decode(doc: &Value, previous: Option<Snapshot>, floor: &ReadFloor) -> Option<Snapshot> {
    let revision = match doc.get("dashboard_revision") {
        None if previous.is_none() => 0,
        _ => doc["dashboard_revision"].as_u64()?,
    };
    // A legacy image establishes a baseline only. The latest list of changed
    // sections cannot distinguish an intervening off/on from two saves of on.
    let sections = match doc.get("dashboard_section_revisions") {
        Some(value) => Some(value.as_object()?),
        None => None,
    };
    let advancing = previous.is_some_and(|p| revision > p.revision);
    if let Some(stamps) = sections.filter(|map| !map.is_empty()) {
        let mut current = false;
        for (name, stamp) in stamps {
            let stamp = stamp.as_u64()?;
            if name.trim().is_empty() || stamp > revision {
                return None;
            }
            // Neither a full read nor a contiguous, single-section write
            // allows a different section to be backdated into its revision.
            if stamp <= floor.mapped_through
                && floor.confirmed.get(name).copied().unwrap_or(0) != stamp
            {
                return None;
            }
            current |= stamp == revision;
        }
        if !current {
            return None;
        }
        if let Some(changed) = doc.get("dashboard_changed_sections") {
            for value in changed.as_array()? {
                let section = value.as_str()?;
                if stamps.get(section)?.as_u64()? != revision {
                    return None;
                }
            }
        }
    } else if advancing {
        return None;
    }
    let tts_revision = sections
        .and_then(|s| s.get("tts"))
        .map_or(Some(0), Value::as_u64)?;
    let needs_marker = tts_revision > 0
        || previous.is_some_and(|p| p.last_disabled != 0 || tts_revision != p.tts_revision);
    let last_disabled = match doc.get("tts_last_disabled_revision") {
        Some(marker) => marker.as_u64()?,
        None if needs_marker => return None,
        None => 0,
    };
    Some(Snapshot {
        revision,
        tts_revision,
        enabled: doc["tts_enabled"].as_bool()?,
        last_disabled,
    })
}

// A rejected read can still prove that a section changed or TTS was turned
// off. Keep these requirements separate from the image applied to the queue.
#[derive(Default)]
struct ReadFloor {
    global: u64,
    // Separate the exact map from lower bounds found in partial reads.
    mapped_through: u64,
    confirmed: HashMap<String, u64>,
    sections: HashMap<String, u64>,
    cuts: BTreeSet<u64>,
}

impl ReadFloor {
    fn accept(&mut self, event: &Value, revision: u64) {
        self.mapped_through = revision;
        self.confirmed.clear();
        if let Some(stamps) = event["dashboard_section_revisions"].as_object() {
            for (name, stamp) in stamps {
                self.confirmed.insert(name.clone(), number(stamp));
            }
        }
        self.sections.clear();
        self.cuts.clear();
    }

    fn require(&mut self, name: &str, revision: u64) {
        if !name.trim().is_empty() {
            let stamp = self.sections.entry(name.to_owned()).or_default();
            *stamp = (*stamp).max(revision);
        }
    }

    fn stamps(&mut self, event: &Value, revision: u64) {
        if let Some(stamps) = event["dashboard_section_revisions"].as_object() {
            for (name, value) in stamps {
                if let Some(stamp) = value
                    .as_u64()
                    .filter(|&r| self.mapped_through < r && r <= revision)
                {
                    self.require(name, stamp);
                }
            }
        }
    }

    fn include(&mut self, event: &Value, revision: u64, previous: Option<Snapshot>) {
        self.global = self.global.max(revision);
        let known = previous.map_or(0, |p| p.revision);
        if revision <= self.mapped_through {
            return;
        }
        self.stamps(event, revision);
        let mut announced_tts = false;
        if let Some(changed) = event["dashboard_changed_sections"].as_array() {
            for name in changed.iter().filter_map(Value::as_str) {
                self.require(name, revision);
                announced_tts |= name == "tts";
            }
        }

        // The marker and its supporting evidence must come from one read.
        // An explicit off at the announced revision can survive a broken map.
        let Some(cut) = event["tts_last_disabled_revision"].as_u64() else {
            return;
        };
        if cut <= known || previous.is_some_and(|p| !p.enabled && cut == known + 1) {
            return;
        }
        let enabled = event["tts_enabled"].as_bool();
        let stamped = event["dashboard_section_revisions"]["tts"]
            .as_u64()
            .is_some_and(|r| cut <= r && r <= revision && (cut != r || enabled != Some(true)));
        if stamped || (announced_tts && enabled == Some(false) && cut == revision) {
            self.cuts.insert(cut);
        }
    }

    fn covered_by(&self, event: &Value, image: Snapshot) -> bool {
        let stamps = &event["dashboard_section_revisions"];
        // A repeat of the same revision needs the exact set of keys.
        // Even adding a new key with stamp zero changes the section map.
        if image.revision == self.mapped_through
            && stamps.as_object().map_or(0, |m| m.len()) != self.confirmed.len()
        {
            return false;
        }
        // Two disables need an intervening enable. Recompute in revision
        // order because a late 8 can rule out 9 and make 10 possible again.
        let required = self.cuts.iter().copied().fold(0, |last, next| {
            if last == 0 || next - last >= 2 {
                next
            } else {
                last
            }
        });
        (required == 0 || image.last_disabled == required)
            && self
                .confirmed
                .iter()
                .chain(&self.sections)
                .all(|(name, &minimum)| match stamps.get(name) {
                    // On a later revision a missing section has the legacy
                    // default zero. A present, malformed stamp is never zero.
                    None => image.revision > self.mapped_through && minimum == 0,
                    Some(value) => value.as_u64().is_some_and(|r| r >= minimum),
                })
    }
}

enum Write {
    Tts(bool),
    Other(String),
}

// The queue models transitions after admission. A cut first confirmed at or
// before the initial admission belongs to the history, not to a new transition.
#[derive(Default)]
struct Panel {
    historical_cut: Option<u64>,
    needs_source: bool,
    floor: ReadFloor,
    writes: BTreeMap<u64, Write>,
}

impl Panel {
    fn restore(&mut self, model: &mut Comparator, initial: &Value) -> Snapshot {
        if let Some(image) = decode(initial, None, &self.floor) {
            if model.observe(image).is_ok() {
                self.floor.accept(initial, image.revision);
                self.historical_cut = Some(0);
                return image;
            }
        }
        // Restore A and the existing reservations from the v1 history. This
        // provisional state cannot authorize new work or supply a cut.
        let revision = initial["dashboard_revision"].as_u64().unwrap_or(0);
        self.floor.include(initial, revision, None);
        let history = Snapshot {
            revision,
            tts_revision: initial["dashboard_section_revisions"]["tts"]
                .as_u64()
                .filter(|&stamp| stamp <= revision)
                .unwrap_or(0),
            enabled: true,
            last_disabled: 0,
        };
        model.observe(history).unwrap();
        history
    }

    fn cut(&self, state: Snapshot) -> Option<u64> {
        self.historical_cut
            .map(|prior| prior.max(state.last_disabled))
    }

    // An explicit contradiction requires a direct source confirmation, which
    // v1 does not provide. Mere omission can be repaired by a complete read.
    fn conflicts(&self, state: Snapshot, event: &Value, revision: u64) -> bool {
        let Some(cut) = self.cut(state) else {
            return false;
        };
        if state.tts_revision == 0 || revision > state.revision {
            return false;
        }
        let stamp = event["dashboard_section_revisions"]["tts"].as_u64();
        let marker = event["tts_last_disabled_revision"].as_u64();
        let opposite = event["tts_enabled"]
            .as_bool()
            .is_some_and(|on| on != state.enabled);
        if revision == state.revision {
            return opposite
                || stamp.is_some_and(|r| r > 0 && r <= revision && r != state.tts_revision)
                || marker.is_some_and(|r| r <= revision && r != cut);
        }
        // A late image can still contradict the active TTS stamp when only
        // another section has advanced. Superseded TTS stamps are harmless.
        stamp == Some(state.tts_revision)
            && state.tts_revision <= revision
            && (opposite || marker.is_some_and(|r| r > cut && r <= state.tts_revision))
    }

    fn record(&mut self, event: &Value) {
        let revision = number(&event["revision"]);
        self.writes
            .entry(revision)
            .or_insert_with(|| match text(&event["section"]) {
                "tts" => Write::Tts(event["enabled"].as_bool().unwrap()),
                name => Write::Other(name.to_owned()),
            });
    }

    // A contiguous write establishes only the section it updated. Project
    // the map before reading hints, without applying a cut or starting audio.
    fn require_written_sections(&mut self, revision: u64) {
        let mut cursor = self.floor.mapped_through;
        while cursor < revision {
            cursor += 1;
            let Some(write) = self.writes.get(&cursor) else {
                break;
            };
            let section = match write {
                Write::Tts(_) => "tts",
                Write::Other(name) => name.as_str(),
            };
            self.floor.confirmed.insert(section.to_owned(), cursor);
            self.floor.mapped_through = cursor;
        }
    }

    // Only a continuous log can drive the write-only scenarios. Never fill
    // in a missing marker on a read, even if the log contains every write.
    fn through(&self, mut state: Snapshot, limit: u64) -> Snapshot {
        while state.revision < limit {
            let Some(change) = self.writes.get(&(state.revision + 1)) else {
                break;
            };
            state.revision += 1;
            if let &Write::Tts(enabled) = change {
                state.tts_revision = state.revision;
                if state.enabled && !enabled {
                    state.last_disabled = state.revision;
                }
                state.enabled = enabled;
            }
        }
        state
    }

    fn ready(&self, state: Snapshot) -> Option<Snapshot> {
        let latest = self.through(state, u64::MAX);
        self.writes
            .last_key_value()
            .is_none_or(|(&rev, _)| rev <= latest.revision)
            .then_some(latest)
    }

    // A read may bridge a gap if it accounts for the known TTS transitions.
    fn consistent(&self, previous: Snapshot, image: Snapshot) -> bool {
        let known = self.through(previous, image.revision);
        if known.revision == image.revision {
            return image == known;
        }
        if image.tts_revision < known.tts_revision || image.last_disabled < known.last_disabled {
            return false;
        }
        let mut last_on = known.enabled.then_some(known.revision);
        for (&rev, change) in self.writes.range(known.revision + 1..=image.revision) {
            let &Write::Tts(on) = change else { continue };
            if image.tts_revision < rev
                || (image.tts_revision == rev && image.enabled != on)
                || (!on && last_on.is_some_and(|r| image.last_disabled <= r))
            {
                return false;
            }
            if on {
                last_on = Some(rev);
            }
        }
        true
    }

    fn observe(&mut self, model: &mut Comparator, event: &Value) {
        let previous = model.queue().snapshot().unwrap();
        // While the reader is valid, consecutive writes can supersede a late
        // event. Once a read fails, a write cannot count as its repair.
        let current = if model.queue().suspended() {
            previous
        } else {
            self.through(previous, u64::MAX)
        };
        // Only our own consecutive writes can advance the floor here. A
        // profile (even from this guild) cannot supply a revision or a cut.
        let kind = &event["type"];
        let guild = event["user_id"].is_null() && (kind.is_null() || kind == "" || kind == "guild");
        let Some(revision) = event["dashboard_revision"].as_u64().filter(|_| guild) else {
            self.floor.global = self.floor.global.max(current.revision);
            return model.invalidate(current.revision);
        };
        if self.conflicts(current, event, revision) {
            self.needs_source = true;
            return model.invalidate(current.revision);
        }
        // The queue may replay a receipt for an older read, even while a
        // newer one is incomplete. A replay cannot confirm the initial cut.
        if self.needs_source || revision < current.revision {
            return;
        }
        // Even a response below the pending global revision can reveal a
        // newer section or cut than the last accepted state.
        self.require_written_sections(revision);
        self.floor.include(event, revision, Some(previous));
        if revision < self.floor.global {
            return;
        }
        let Some(mut image) = decode(event, Some(previous), &self.floor)
            .filter(|image| self.floor.covered_by(event, *image))
        else {
            return model.invalidate(revision);
        };
        // A confirmed historical cut (e.g. 3 for a reservation admitted at 7)
        // must survive rereads without evicting the reservation or replaying it.
        let prior = match self.historical_cut {
            Some(cut) => cut,
            None if image.last_disabled < previous.tts_revision => image.last_disabled,
            None => 0,
        };
        if image.last_disabled < prior {
            return model.invalidate(revision);
        }
        if image.last_disabled == prior {
            image.last_disabled = 0;
        }
        if !self.consistent(previous, image) {
            return model.invalidate(revision);
        }
        if model.observe(image).is_err() {
            assert!(model.queue().suspended());
        } else {
            // A cancellation can still block playback after a successful read.
            self.floor.accept(event, image.revision);
            self.historical_cut = Some(prior);
        }
    }
}

fn main() {
    let path = std::env::args_os().nth(1).expect("path to v1/voice.json");
    let data: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
    assert_eq!(data["version"], 1);
    let guild = text(&data["guild_id"]).parse().unwrap();
    let cases = data["cases"].as_array().unwrap();
    assert!(!cases.is_empty());
    for case in cases {
        let mut initial = data["initial"].clone();
        if let Some(overrides) = case["initial_overrides"].as_object() {
            initial.as_object_mut().unwrap().extend(overrides.clone());
        }
        run(guild, &initial, case);
        println!("{} ok", text(&case["id"]));
    }
}

fn run(guild_id: u64, initial: &Value, case: &Value) {
    let session = &initial["session"];
    let origin = Session {
        bot_id: text(&session["bot_id"]).parse().unwrap(),
        worker_id: text(&session["worker_id"]).into(),
        generation: number(&session["generation"]),
    };
    let mut model = Comparator::new(guild_id, origin.clone(), 20).unwrap();
    let mut panel = Panel::default();
    let latest = panel.restore(&mut model, initial);
    assert_eq!(model.queue().generation(), initial["queue_generation"]);

    // The initial playing item and delayed play have no queue token in v1.
    let mut names = HashMap::from([(1, "A".to_owned())]);
    let mut starts_a = 0;
    let mut starts_b = 0;
    let mut finished = vec![];
    let mut cancel = None;
    let mut music = text(&initial["music"]["state"]);
    let mut play_a = Play {
        token: 1,
        command_id: String::new(),
        tts_request_id: String::new(),
    };
    let mut start_a = |model: &mut Comparator, item: &Value, state: Snapshot| {
        play_a.command_id = text(&item["command_id"]).into();
        play_a.tts_request_id = text(&item["tts_request_id"]).into();
        let entry = Entry {
            token: 1,
            group: "a".into(),
            signature: "a".into(),
        };
        if !model.admit(state, vec![entry]).unwrap().accepted {
            return false;
        }
        assert_eq!(model.reserve(), Some(1));
        assert!(model.prepared(1));
        if let Some(deadline) = item.get("deadline_ms") {
            model
                .try_start_until(
                    state,
                    play_a.clone(),
                    number(&item["at_ms"]),
                    number(deadline),
                )
                .unwrap()
        } else {
            model.try_start(state, play_a.clone()).unwrap()
        }
    };
    if !initial["playing"].is_null() {
        let playing = &initial["playing"];
        assert_eq!(playing["first_frame_observed"], true);
        assert_eq!(playing["id"], "A");
        assert!(start_a(&mut model, playing, latest));
        starts_a += 1;
    }
    let mut enqueue = |model: &mut Comparator, item: &Value, state: Snapshot| {
        let entry: Entry = serde_json::from_value(item.clone()).unwrap();
        assert_eq!(item["admission_revision"], state.revision);
        let token = entry.token;
        let result = model.admit(state, vec![entry]);
        if model.queue().suspended() {
            assert!(!result.is_ok_and(|admission| admission.accepted));
        } else {
            assert!(result.unwrap().accepted);
            names.insert(token, text(&item["id"]).to_owned());
        }
    };
    if !initial["reserved"].is_null() {
        enqueue(&mut model, &initial["reserved"], latest);
        assert_eq!(model.reserve(), initial["reserved"]["token"].as_u64());
    }
    for item in initial["pending"].as_array().unwrap() {
        enqueue(&mut model, item, latest);
    }

    if panel.historical_cut.is_none() {
        model.invalidate(latest.revision);
    }

    let mut events = case["events"].as_array().unwrap().clone();
    events.sort_by_key(|e| (number(&e["at_ms"]), number(&e["seq"])));
    let mut lost = None;
    let mut redelivered = None;
    let mut tts_effects = 0;
    let mut target = None;
    for e in &events {
        let event = text(&e["event"]);
        if matches!(event, "write" | "observe") {
            if let Some(id) = e.get("guild_id") {
                let target = id.as_u64().unwrap_or_else(|| text(id).parse().unwrap());
                if target != guild_id {
                    continue;
                }
            }
        }
        let before = model.queue().snapshot().unwrap();
        let latest = if matches!(event, "admit" | "try_first_frame" | "delayed_play") {
            if model.queue().suspended() {
                continue;
            }
            let Some(ready) = panel.ready(before) else {
                continue;
            };
            ready
        } else {
            before
        };
        match event {
            "write" => panel.record(e),
            "observe" => panel.observe(&mut model, e),
            "admit" => enqueue(&mut model, e, latest),
            "prepared" => {
                model.prepared(number(&e["token"]));
            }
            "try_first_frame" => {
                assert_eq!(e["id"], "B");
                let b = Play {
                    token: number(&initial["reserved"]["token"]),
                    command_id: "cb".into(),
                    tts_request_id: "fb".into(),
                };
                match model.try_start(latest, b) {
                    Ok(started) => starts_b += usize::from(started),
                    Err(_) => assert!(model.queue().suspended()),
                }
            }
            "finished" => {
                let id = text(&e["id"]);
                let (cmd, request) = match id {
                    "A" => (
                        text(&initial["playing"]["command_id"]),
                        text(&initial["playing"]["tts_request_id"]),
                    ),
                    "B" => ("cb", "fb"),
                    _ => panic!("unexpected completion {id}"),
                };
                assert!(model.resolve(&origin, cmd, request, Outcome::Completed));
                finished.push(id);
            }
            "lost_receipt" => {
                assert_eq!(e["section"], "tts");
                lost = Some(
                    model
                        .queue()
                        .receipt(number(&e["revision"]))
                        .unwrap()
                        .clone(),
                );
            }
            "redeliver" => {
                // Re-delivery reads a saved result. It is not a fresh snapshot
                // and must never lift a suspension caused by an invalid image.
                assert_eq!(e["section"], "tts");
                let receipt = model.queue().receipt(number(&e["revision"])).unwrap();
                assert_eq!(&lost.take().unwrap(), receipt);
                redelivered = Some(receipt.discarded.len());
            }
            "bind_worker" => model.bind(Session {
                worker_id: text(&e["worker_id"]).into(),
                ..origin.clone()
            }),
            "clear" => {
                let intent = model.clear(text(&e["command_id"])).unwrap().unwrap();
                assert_eq!(intent.tts_request_id, e["tts_request_id"]);
                assert_eq!(intent.session, origin);
                target = Some(intent.session.worker_id.clone());
                cancel = Some(intent);
            }
            "cancel_confirmed" => {
                let intent = cancel.take().unwrap();
                assert_eq!(intent.command_id, e["command_id"]);
                assert!(model.confirm_cancel(&intent));
            }
            "lost_response" => assert_eq!(
                model.lost_response(text(&e["command_id"])),
                Some(origin.clone())
            ),
            "music_finished" => {
                assert_eq!(e["queue_item_id"], initial["music"]["queue_item_id"]);
                music = "idle";
            }
            "receipt_unavailable" => assert_eq!(e["worker_id"], origin.worker_id),
            "cancel_tts" => model
                .cancelled_before_play(Cancel {
                    command_id: text(&e["command_id"]).into(),
                    tts_request_id: text(&e["tts_request_id"]).into(),
                    guild_id,
                    session: origin.clone(),
                })
                .unwrap(),
            // Only the executor restarts. The caller keeps its cancellation.
            "restart_executor" => model.bind(origin.clone()),
            "delayed_play" => {
                starts_a += usize::from(start_a(&mut model, e, latest));
            }
            event => panic!("unexpected event {event}"),
        }
        tts_effects +=
            usize::from(model.queue().snapshot().unwrap().tts_revision != before.tts_revision);
    }

    // Observe a final write, but a rejected read requires an explicit correction.
    if !model.queue().suspended() {
        let before = model.queue().snapshot().unwrap();
        if let Some(latest) = panel.ready(before) {
            if latest.revision > before.revision {
                model.observe(latest).unwrap();
                tts_effects += usize::from(latest.tts_revision != before.tts_revision);
            }
        } else if let Some((&revision, _)) = panel.writes.last_key_value() {
            model.invalidate(revision);
        }
    }
    let queue = model.queue();
    let state = queue.snapshot().unwrap();
    for (key, expected) in case["expect"].as_object().unwrap() {
        let result = match key.as_str() {
            "revision" => json!(state.revision),
            "tts_revision" => json!(state.tts_revision),
            "suspended" => json!(queue.suspended()),
            "redelivered_count" => json!(redelivered),
            "cut" => json!(panel.cut(state)),
            "next" => json!(queue.next().map(|t| &names[&t])),
            "playing" => json!(queue.current().map(|t| &names[&t])),
            "starts_A" => json!(starts_a),
            "starts_B" => json!(starts_b),
            "finished_once" => json!(finished),
            "discarded_once" => json!(queue
                .discarded()
                .iter()
                .map(|t| &names[t])
                .collect::<Vec<_>>()),
            "queue_generation" => json!(queue.generation()),
            "cancel_target" => json!(target),
            "retry" => json!(model.retry_allowed(&play_a.command_id)),
            "outcome_A" => match model.outcome(&play_a.command_id).unwrap() {
                Outcome::Cancelled => json!("cancelled"),
                Outcome::Unknown => json!("unknown"),
                other => panic!("unexpected A outcome {other:?}"),
            },
            "music" => json!(music),
            "section_effects" => {
                // Only TTS belongs to 03B. Birthday belongs to 03A.
                assert_eq!(expected.get("tts").map_or(0, number), tts_effects as u64);
                assert!(lost.is_none());
                continue;
            }
            _ => panic!("unexpected expectation {key}"),
        };
        assert_eq!(result, *expected, "{} {key}", case["id"]);
    }
}

#[cfg(test)]
#[path = "voice/cut.rs"]
mod cut;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_missing_section_defaults_to_zero_even_after_a_birthday_write() {
        let floor = ReadFloor::default();
        let legacy = decode(
            &json!({"dashboard_revision":7, "tts_enabled":true}),
            None,
            &floor,
        )
        .unwrap();
        let birthday = json!({"dashboard_revision":8, "tts_enabled":true,
            "dashboard_section_revisions":{"birthday":8}});
        assert_eq!(legacy.tts_revision, 0);
        assert_eq!(
            decode(&birthday, Some(legacy), &floor),
            Some(Snapshot {
                revision: 8,
                ..legacy
            })
        );
    }

    #[test]
    fn the_last_changed_section_alone_cannot_authorize_a_reserved_frame() {
        let initial = json!({"dashboard_revision":7,"tts_enabled":true,
            "queue_generation":0, "session":{"bot_id":"1","worker_id":"w1","generation":7},
            "music":{"state":"playing"},"pending":[],
            "reserved":{"id":"B","token":2,"group":"b","signature":"b","admission_revision":7}});
        let case = json!({"id":"ambiguous-writer","events":[
            {"at_ms":101,"seq":1,"event":"prepared","token":2},
            {"at_ms":102,"seq":2,"event":"observe","dashboard_revision":9,
             "dashboard_changed_sections":["tts"],"tts_enabled":true},
            {"at_ms":103,"seq":3,"event":"try_first_frame","id":"B"}
        ],"expect":{"revision":7,"suspended":true,"starts_B":0,"next":"B"}});
        for stamps in [
            None,
            Some(json!({})),
            Some(json!({"birthday":8})),
            Some(json!({"birthday":9})),
        ] {
            let mut partial = case.clone();
            if let Some(stamps) = stamps {
                partial["events"][1]["dashboard_section_revisions"] = stamps;
            }
            run(1, &initial, &partial);
            for cut in [0, 8] {
                let mut fixed = partial.clone();
                fixed["events"].as_array_mut().unwrap().extend([
                    json!({"at_ms":104,"seq":4,"event":"observe","dashboard_revision":9,
                        "dashboard_section_revisions":{"tts":9},"tts_enabled":true,
                        "tts_last_disabled_revision":cut}),
                    json!({"at_ms":105,"seq":5,"event":"try_first_frame","id":"B"}),
                ]);
                if let Some(stamp) =
                    partial["events"][1]["dashboard_section_revisions"].get("birthday")
                {
                    // A TTS-only reread still omits the observed birthday stamp.
                    run(1, &initial, &fixed);
                    let mut full = fixed["events"][3].clone();
                    full["at_ms"] = json!(106);
                    full["seq"] = json!(6);
                    full["dashboard_section_revisions"]["birthday"] = stamp.clone();
                    fixed["events"].as_array_mut().unwrap().extend([
                        full,
                        json!({"at_ms":107,"seq":7,"event":"try_first_frame","id":"B"}),
                    ]);
                }
                fixed["expect"] = json!({"revision":9,"suspended":false,"cut":cut,
                    "starts_B":u64::from(cut==0),"discarded_once":if cut==0 {vec![]} else {vec!["B"]}});
                run(1, &initial, &fixed);
            }
        }
    }

    #[test]
    fn an_invalid_observation_cannot_be_repaired_by_the_writers_log() {
        let mut initial = json!({"dashboard_revision":7, "tts_enabled":true,
            "queue_generation":0, "session":{"bot_id":"1", "worker_id":"w1", "generation":7},
            "music":{"state":"playing"}, "pending":[]});
        let mut case = json!({"id":"missing-marker", "events":[
            {"at_ms":1, "seq":1, "event":"write", "section":"tts", "revision":8, "enabled":false},
            {"at_ms":2, "seq":2, "event":"write", "section":"tts", "revision":9, "enabled":true},
            {"at_ms":3, "seq":3, "event":"observe", "dashboard_revision":9,
                "dashboard_section_revisions":{"tts":9}, "tts_enabled":true}
        ], "expect":{"revision":7,"suspended":true,"section_effects":{"tts":0}}});
        run(1, &initial, &case);
        initial["dashboard_section_revisions"] = json!({"tts":7});
        run(1, &initial, &case);
        let mut corrected = case["events"][2].clone();
        corrected["seq"] = json!(4);
        corrected["tts_last_disabled_revision"] = json!(8);
        case["events"].as_array_mut().unwrap().push(corrected);
        case["expect"] =
            json!({"revision":9,"cut":8,"suspended":false,"section_effects":{"tts":1}});
        run(1, &initial, &case);
    }
}
