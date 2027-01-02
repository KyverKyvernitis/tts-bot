//! #56. Exercitar admissão durável e as autoridades de acesso sem Discord.
use bot::receipts::{CAPACITY, RETENTION_MS};
use guild_source::{
    gateway::{Dispatch, DispatchKind, Gateway},
    hybrid::{Access, Hybrid},
    pool::GuildPool,
    Source,
};
use osaka_store::{Error, GuildId};
use serde_json::{json, Value};
use std::{
    fs,
    path::PathBuf,
    sync::{
        atomic::{AtomicU64, Ordering},
        mpsc::{channel, Receiver},
        Arc, Mutex,
    },
    thread,
    time::{Duration, Instant},
};

const TIMEOUT: Duration = Duration::from_secs(15);

#[derive(Clone, Default)]
struct Settings(Option<Arc<Mutex<Receiver<()>>>>);

impl Source for Settings {
    fn fetch(&mut self, id: GuildId) -> Result<Vec<Value>, Error> {
        if id.get() == 1 {
            if let Some(block) = self.0.take() {
                block.lock().unwrap().recv_timeout(TIMEOUT).unwrap();
            }
        }
        Ok(vec![
            json!({"guild_id":id, "type":"guild", "dashboard_revision":7,
            "bot_prefix":"_", "dashboard_section_revisions":{"tts":7},
            "tts_enabled":true,"tts_last_disabled_revision":0}),
        ])
    }
}

struct Lab {
    dir: PathBuf,
    time: Arc<AtomicU64>,
}

impl Lab {
    fn new() -> Self {
        static NEXT: AtomicU64 = AtomicU64::new(0);
        let id = NEXT.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!("hybrid-{}-{id}", std::process::id()));
        fs::create_dir(&dir).unwrap();
        Lab {
            dir,
            time: Arc::default(),
        }
    }

    fn open(&self, settings: Settings) -> Hybrid<Settings> {
        let pool = GuildPool::new(2, 64, 2, move |_| settings.clone()).unwrap();
        let time = self.time.clone();
        Hybrid::with_receipts(
            pool,
            "10".parse().unwrap(),
            move || time.load(Ordering::Relaxed),
            &self.dir,
        )
        .unwrap()
    }

    fn advance(&self, ms: u64) {
        self.time.fetch_add(ms, Ordering::Relaxed);
    }
}

impl Drop for Lab {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.dir);
    }
}

fn access(guild: u64, utility: bool) -> Access {
    serde_json::from_value(json!({
        "guild_id":guild.to_string(),"actor_id":"12","channel_id":"11","utility":utility,
        "author_bot":false,"antibot":false,"update_channel":false,"until_ms":u64::MAX
    }))
    .unwrap()
}

fn ping(guild: u64, event: u64) -> Dispatch {
    Dispatch {
        kind: DispatchKind::MessageCreate,
        seq: event,
        data: json!({
            "id": event.to_string(),"guild_id":guild.to_string(),"author":{"id":"12"},
            "channel_id":"11","content":"_ping"
        }),
    }
}

fn drain(router: &mut Hybrid<Settings>) -> Vec<Value> {
    let mut rows = Vec::new();
    let until = Instant::now() + TIMEOUT;
    while router.pending() != 0 {
        if let Some(row) = router.poll() {
            rows.push(row);
        } else {
            assert!(Instant::now() < until, "sem progresso");
            thread::yield_now();
        }
    }
    rows
}

#[test]
fn permissions_and_deadlines_are_not_renewed_while_waiting_for_sync() {
    let lab = Lab::new();
    let mut h = lab.open(Settings::default());
    h.cache(access(1, false)).unwrap();
    h.submit(ping(1, 20), 100).unwrap();
    h.cache(access(1, true)).unwrap();
    h.submit(ping(1, 21), 100).unwrap();
    assert!(matches!(h.reconfirm("1".parse().unwrap()), Err("busy")));
    h.cache(access(1, false)).unwrap();
    h.cache(access(1, true)).unwrap();
    h.submit(ping(1, 22), 5).unwrap();
    lab.advance(5);
    let rows = drain(&mut h);
    assert_eq!(
        rows,
        [
            json!({"event_id":"20","error":"denied"}),
            json!({"event_id":"21","error":"revoked"}),
            json!({"event_id":"22","error":"expired"}),
        ]
    );
    assert_eq!(h.metrics().submitted, 0);
    h.close().unwrap();

    let mut h = lab.open(Settings::default());
    h.cache(access(1, true)).unwrap();
    for id in 20..=22 {
        let mut replay = ping(1, id);
        replay.seq += 100;
        assert_eq!(h.submit(replay.clone(), 1000), Err("duplicate"));
        replay.data["content"] = json!("_PING");
        assert_eq!(h.submit(replay, 1000), Err("conflict"));
    }
    // Antes do piso, um ID menor inédito ainda é admissível.
    h.submit(ping(1, 19), 100).unwrap();
    assert_eq!(drain(&mut h)[0]["result"]["route"], "ping");
    lab.advance(RETENTION_MS - 1);
    assert_eq!(h.submit(ping(1, 19), u64::MAX), Err("duplicate"));
    lab.advance(1);
    assert_eq!(h.submit(ping(1, 19), u64::MAX), Err("stale"));
    h.submit(ping(1, 23), u64::MAX).unwrap();
    assert_eq!(drain(&mut h)[0]["ok"], true);
    h.close().unwrap();
    let mut h = lab.open(Settings::default());
    assert_eq!(h.submit(ping(1, 19), u64::MAX), Err("stale"));
    assert_eq!(h.submit(ping(1, 23), u64::MAX), Err("duplicate"));
}

#[test]
fn saturation_distinguishes_consumed_refusals_from_unadmitted_work() {
    let lab = Lab::new();
    let mut h = lab.open(Settings::default());
    h.cache(access(1, true)).unwrap();
    // Não consultar ACKs enquanto preenche as duas filas.
    for id in 1..=128 {
        h.submit(ping(1, id), 100).unwrap();
    }
    assert_eq!(h.submit(ping(1, 129), 100), Err("receipt_busy"));
    assert_eq!(h.submit(ping(1, 1), 100), Err("duplicate"));
    assert_eq!(h.submit(ping(2, 1), 100), Err("conflict"));
    assert_eq!(h.metrics().submitted, 0);
    let rows = drain(&mut h);
    assert_eq!(rows.len(), 128);
    assert_eq!(rows.iter().filter(|r| r["ok"] == true).count(), 64);
    assert_eq!(rows.iter().filter(|r| r["error"] == "busy").count(), 64);
    h.close().unwrap();

    let mut h = lab.open(Settings::default());
    h.cache(access(1, true)).unwrap();
    for id in 1..=128 {
        assert_eq!(h.submit(ping(1, id), 100), Err("duplicate"));
    }
    h.submit(ping(1, 129), 100).unwrap();
    assert_eq!(drain(&mut h)[0]["ok"], true);
    assert_eq!(h.metrics().submitted, 1);
}

#[test]
fn pinned_work_survives_compactions_while_another_guild_and_heartbeats_advance() {
    let lab = Lab::new();
    let (release, block) = channel();
    let mut h = lab.open(Settings(Some(Arc::new(Mutex::new(block)))));
    h.cache(access(1, true)).unwrap();
    h.cache(access(2, true)).unwrap();
    let mut gateway = Gateway::new(Vec::new());
    gateway
        .feed(json!({"op":10,"d":{"heartbeat_interval":10}}), 0)
        .unwrap();
    h.submit(ping(1, 1), u64::MAX).unwrap();
    let mut beats = 0;
    // A primeira consulta fica retida enquanto duas compactações
    // preservam seu recibo e a outra guilda continua avançando.
    for start in (2..=CAPACITY as u64 + 2).step_by(32) {
        for id in start..start + 32 {
            h.submit(ping(2, id), u64::MAX).unwrap();
        }
        let mut received = 0;
        let until = Instant::now() + TIMEOUT;
        while received < 32 {
            if let Some(row) = h.poll() {
                assert_eq!(row["guild_id"], "2");
                assert_eq!(row["event_id"], (start + received).to_string());
                assert_eq!(row["ok"], true);
                received += 1;
            } else {
                assert!(Instant::now() < until);
                thread::yield_now();
            }
        }
        beats += 1;
        let now = beats * 10;
        lab.advance(10);
        gateway.tick(now).unwrap();
        assert_eq!(gateway.transport_mut().pop().unwrap()["op"], 1);
        gateway.feed(json!({"op":11}), now).unwrap();
        assert_eq!(h.submit(ping(1, 1), u64::MAX), Err("duplicate"));
        assert_eq!(h.submit(ping(2, 1), u64::MAX), Err("conflict"));
    }
    assert_eq!(h.metrics().running, 1);
    assert_eq!(h.submit(ping(2, 2), u64::MAX), Err("stale"));
    h.invalidate_access();
    release.send(()).unwrap();
    assert_eq!(drain(&mut h), [json!({"event_id":"1","error":"revoked"})]);
    h.close().unwrap();

    let mut h = lab.open(Settings::default());
    assert_eq!(h.submit(ping(1, 1), 5000), Err("duplicate"));
    assert_eq!(h.submit(ping(2, 2), 5000), Err("stale"));
    assert_eq!(h.metrics().submitted, 0);
}

#[test]
fn restart_does_not_restore_permissions_or_keep_message_text() {
    let lab = Lab::new();
    let mut h = lab.open(Settings::default());
    h.cache(access(1, true)).unwrap();
    let mut other = ping(1, 90);
    let marker = "texto-unico-nao-registrar";
    other.data["content"] = json!(marker);
    h.submit(other.clone(), 100).unwrap();
    assert_eq!(drain(&mut h)[0]["error"], "unsupported");
    h.close().unwrap();
    let bytes = fs::read(lab.dir.join("receipts.wal")).unwrap();
    assert!(!bytes.windows(marker.len()).any(|w| w == marker.as_bytes()));
    let mut h = lab.open(Settings::default());
    assert_eq!(h.submit(other, 100), Err("duplicate"));
    h.submit(ping(1, 91), 100).unwrap();
    assert_eq!(drain(&mut h)[0]["error"], "unknown_member");
    assert_eq!(h.metrics().submitted, 0);
}
