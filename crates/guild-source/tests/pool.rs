//! #56. Sincronização por sinais. O prazo só limita esperas em caso de falha.
use guild_source::{
    gateway::Gateway,
    pool::{GuildPool, SubmitError},
    Source,
};
use osaka_store::{Error, GuildId};
use serde_json::{json, Value};
use std::{
    io,
    sync::{
        mpsc::{channel, Receiver, RecvTimeoutError, Sender, TryRecvError},
        Arc, Mutex,
    },
    time::Duration,
};

const LIMIT: Duration = Duration::from_secs(5);

fn guilds() -> (GuildId, GuildId) {
    // Acima de 2^53, ambas com o mesmo resto na divisão por dois.
    (
        "9007199254740993".parse().unwrap(),
        "9007199254740995".parse().unwrap(),
    )
}

fn receive<T>(rx: Receiver<T>) -> T {
    rx.recv_timeout(LIMIT).unwrap()
}

struct Fixture {
    expected: GuildId,
    calls: usize,
    gate: Option<(Sender<()>, Receiver<()>)>,
}

fn fixture(expected: GuildId) -> Fixture {
    Fixture {
        expected,
        calls: 0,
        gate: None,
    }
}

impl Source for Fixture {
    fn fetch(&mut self, id: GuildId) -> Result<Vec<Value>, Error> {
        assert_eq!(self.expected, id);
        if let Some((entered, resume)) = self.gate.take() {
            entered.send(()).unwrap();
            receive(resume);
        }
        self.calls += 1;
        let prefix = if self.calls == 1 { "!" } else { "?" };
        Ok(vec![json!({
            "type":"guild","guild_id":id,"dashboard_revision":7,
            "dashboard_section_revisions":{"tts":7},"tts_enabled":true,
            "tts_last_disabled_revision":0,"bot_prefix":prefix
        })])
    }
}

fn ping(id: GuildId, content: &str) -> Value {
    json!({"guild_id":id,"op":"command","command":{
        "bot_id":10,"channel_id":11,"actor_id":12,"event_id":13,"utility":true,
        "now_ms":1,"deadline_ms":2,"input":{"kind":"message","content":content}
    }})
}

#[test]
fn slow_fetch_keeps_a_in_order_without_stalling_b_or_heartbeat() {
    let (a, b) = guilds();
    let (entered, started) = channel();
    let (release, resume) = channel();
    let gate = Mutex::new(Some((entered, resume)));
    let pool = GuildPool::new(2, 4, 2, move |id| {
        let mut source = fixture(id);
        if id == a {
            source.gate = gate.lock().unwrap().take();
        }
        source
    })
    .unwrap();
    let submit = |id, event| {
        pool.try_submit(id, move |bot| bot.step(event).unwrap())
            .unwrap()
    };
    let mut gateway = Gateway::new(Vec::new());
    gateway
        .feed(json!({"op":10,"d":{"heartbeat_interval":100}}), 0)
        .unwrap();
    gateway
        .feed(
            json!({"op":0,"s":1,"t":"READY","d":{"session_id":"lab-u1"}}),
            1,
        )
        .unwrap();
    let first = submit(a, json!({"guild_id":a,"op":"observe"}));
    receive(started);
    let refresh = submit(a, json!({"guild_id":a,"op":"refresh"}));
    let command = submit(a, ping(a, "?ping"));
    let other = submit(b, json!({"guild_id":b,"op":"observe"}));
    gateway.tick(100).unwrap();
    assert_eq!(gateway.transport()[1], json!({"op":1,"d":1}));
    gateway.feed(json!({"op":11}), 101).unwrap();
    assert_eq!(receive(other)["ok"], true);
    assert_eq!(
        receive(submit(b, ping(b, "!ping")))["result"]["route"],
        "ping"
    );
    for pending in [&first, &refresh, &command] {
        assert_eq!(pending.try_recv(), Err(TryRecvError::Empty));
    }
    assert_eq!(pool.metrics().queued, 2);
    release.send(()).unwrap();
    assert_eq!(receive(first)["ok"], true);
    assert_eq!(receive(refresh)["ok"], true);
    assert_eq!(receive(command)["result"]["route"], "ping");
    assert_eq!(receive(submit(a, ping(a, "?ping")))["error"], "duplicate");
    let m = pool.shutdown();
    assert_eq!(
        (m.workers, m.peak_running, m.guilds, m.completed),
        (2, 2, 2, 6)
    );
}

#[test]
fn burst_counts_running_work_rejects_excess_and_drains_even_abandoned_replies() {
    const MAX: usize = 32;
    let (a, b) = guilds();
    let pool = GuildPool::new(2, MAX, 2, fixture).unwrap();
    let (entered, started) = channel();
    let (release, resume) = channel();
    drop(
        pool.try_submit(a, move |_| {
            entered.send(()).unwrap();
            receive(resume);
        })
        .unwrap(),
    );
    receive(started);
    let order = Arc::new(Mutex::new(Vec::new()));
    for i in 1..MAX {
        let order = Arc::clone(&order);
        drop(
            pool.try_submit(a, move |_| order.lock().unwrap().push(i))
                .unwrap(),
        );
    }
    for _ in 0..2 * MAX {
        assert_eq!(pool.try_submit(b, |_| ()).unwrap_err(), SubmitError::Full);
    }
    let m = pool.metrics();
    assert_eq!(
        (m.running, m.queued, m.outstanding, m.guilds),
        (1, MAX - 1, MAX, 1)
    );
    pool.close();
    assert_eq!(pool.try_submit(a, |_| ()).unwrap_err(), SubmitError::Closed);
    release.send(()).unwrap();
    let m = pool.shutdown();
    assert_eq!(*order.lock().unwrap(), (1..MAX).collect::<Vec<_>>());
    assert_eq!((m.submitted, m.completed, m.abandoned), (MAX, MAX, MAX));
    assert_eq!(
        (m.peak_running, m.peak_queued, m.peak_outstanding),
        (1, MAX - 1, MAX)
    );
    assert_eq!((m.outstanding, m.running, m.queued, m.failed), (0, 0, 0, 0));
    assert_eq!(m.rejected, 2 * MAX + 1);
}

#[test]
fn limits_are_positive_and_an_idle_session_retains_its_history() {
    for (workers, jobs, guilds) in [(0, 1, 1), (1, 0, 1), (1, 1, 0)] {
        let err = GuildPool::new(workers, jobs, guilds, fixture)
            .err()
            .unwrap();
        assert_eq!(err.kind(), io::ErrorKind::InvalidInput);
    }
    let (a, b) = guilds();
    let pool = GuildPool::new(1, 1, 1, fixture).unwrap();
    let step = |event| {
        receive(
            pool.try_submit(a, move |bot| bot.step(event).unwrap())
                .unwrap(),
        )
    };
    assert_eq!(step(json!({"op":"observe","guild_id":a}))["ok"], true);
    assert_eq!(step(ping(a, "!ping"))["result"]["route"], "ping");
    assert_eq!(
        pool.try_submit(b, |_| ()).unwrap_err(),
        SubmitError::GuildLimit
    );
    assert_eq!(step(ping(a, "!ping"))["error"], "duplicate");
    let m = pool.shutdown();
    assert_eq!((m.guilds, m.completed, m.rejected, m.failed), (1, 3, 1, 0));
}

#[test]
fn a_panic_quarantines_only_its_session_and_releases_all_slots() {
    let (a, b) = guilds();
    for in_factory in [true, false] {
        let (entered, started) = channel();
        let (release, resume) = channel();
        let fail = Arc::new(Mutex::new(Some(move || {
            entered.send(()).unwrap();
            receive(resume);
            panic!("falha sintética");
        })));
        let factory = Arc::clone(&fail);
        let pool = GuildPool::new(1, 2, 2, move |id| {
            if in_factory && id == a {
                factory.lock().unwrap().take().unwrap()();
            }
            fixture(id)
        })
        .unwrap();
        let first = pool
            .try_submit(a, move |_| {
                fail.lock().unwrap().take().unwrap()();
            })
            .unwrap();
        receive(started);
        let second = pool.try_submit(a, |_| ()).unwrap();
        release.send(()).unwrap();
        for rx in [first, second] {
            assert_eq!(rx.recv_timeout(LIMIT), Err(RecvTimeoutError::Disconnected));
        }
        assert_eq!(pool.try_submit(a, |_| ()).unwrap_err(), SubmitError::Failed);
        assert_eq!(receive(pool.try_submit(b, |_| 42).unwrap()), 42);
        let m = pool.shutdown();
        assert_eq!(
            (m.submitted, m.failed, m.completed, m.outstanding),
            (3, 2, 1, 0)
        );
    }
}

#[test]
fn a_backlog_yields_to_other_ready_guilds_even_while_closing() {
    let (a, b) = guilds();
    let pool = GuildPool::new(1, 5, 2, fixture).unwrap();
    let (entered, started) = channel();
    let (release, resume) = channel();
    let first = pool
        .try_submit(a, move |_| {
            entered.send(()).unwrap();
            receive(resume);
        })
        .unwrap();
    receive(started);
    let (send, order) = channel();
    for (id, seq) in [(a, 1), (a, 2), (b, 1), (b, 2)] {
        let send = send.clone();
        drop(
            pool.try_submit(id, move |_| send.send((id, seq)).unwrap())
                .unwrap(),
        );
    }
    // O dono do Gateway pode sair sem ficar preso à consulta em andamento.
    drop(pool);
    release.send(()).unwrap();
    receive(first);
    for next in [(b, 1), (a, 1), (b, 2), (a, 2)] {
        assert_eq!(order.recv_timeout(LIMIT).unwrap(), next);
    }
}
