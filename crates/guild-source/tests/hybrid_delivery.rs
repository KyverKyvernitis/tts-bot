//! Testes da autorização na fronteira Gateway → supervisor, antes do Python.
#![cfg(unix)]
use guild_source::{
    gateway::{Dispatch, DispatchKind},
    hybrid::{Access, Hybrid},
    pool::GuildPool,
    Source,
};
use osaka_store::GuildId;
use serde_json::{json, Value};
use std::{
    sync::{
        atomic::{AtomicU64, Ordering},
        Arc,
    },
    time::{Duration, Instant},
};

struct Panel;

impl Source for Panel {
    fn fetch(&mut self, guild: GuildId) -> Result<Vec<Value>, osaka_store::Error> {
        Ok(vec![
            json!({"guild_id":guild, "type":"guild", "bot_prefix":"ΟΣ",
            "dashboard_revision":7,"dashboard_section_revisions":{"tts":7},
            "tts_enabled":true,"tts_last_disabled_revision":0}),
        ])
    }
}

fn access() -> Access {
    serde_json::from_value(json!({"guild_id":"1","channel_id":"11","actor_id":"12",
        "until_ms":9000,"antibot":false,"author_bot":false,"update_channel":false,
        "utility":true,"manage_threads":true,"card":null}))
    .unwrap()
}

fn fixture() -> (Hybrid<Panel>, Arc<AtomicU64>) {
    let clock = Arc::new(AtomicU64::new(0));
    let time = clock.clone();
    let pool = GuildPool::new(1, 8, 8, |_| Panel).unwrap();
    let mut router = Hybrid::new(pool, "10".parse().unwrap(), move || {
        time.load(Ordering::SeqCst)
    });
    router.cache(access()).unwrap();
    (router, clock)
}

fn message(id: &str, text: &str) -> Dispatch {
    Dispatch {
        kind: DispatchKind::MessageCreate,
        seq: 1,
        data: json!({"id":id,"author":{"id":"12"},
        "channel_id":"11","guild_id":"1","content":text}),
    }
}

fn wait(router: &mut Hybrid<Panel>) -> Value {
    let stop = Instant::now() + Duration::from_secs(3);
    loop {
        if let Some(reply) = router.poll() {
            return reply;
        }
        assert!(Instant::now() < stop);
        std::thread::yield_now();
    }
}

#[test]
fn only_one_handoff_per_admission_and_no_stale_access() {
    let (mut router, clock) = fixture();
    let id = "900".parse().unwrap();
    assert_eq!(
        router.submit(message("901", "ΟΣhelp"), 1000),
        Err("unsupported")
    );
    router.enable_supervised_help();
    router
        .submit(message("900", " ΟΣHeLp   Voz na call "), 1000)
        .unwrap();
    let reply = wait(&mut router);
    assert_eq!(
        reply["request"],
        json!({"v":1,"op":"help.open","event_id":"900","actor_id":"12",
      "guild_id":"1","channel_id":"11","source":"prefix","subject":"Voz na call",
      "bot_prefix":"ΟΣ","remaining_ms":1000})
    );
    clock.store(510, Ordering::SeqCst);
    assert_eq!(router.take_delivery(id), Ok((1, 490)));
    assert_eq!(router.take_delivery(id), Err("duplicate"));
    router.cache(access()).unwrap();
    assert_eq!(router.finish_feedback(id, b"{}\n"), Err("revoked"));
    assert_eq!(router.finish_feedback(id, b"{}\n"), Err("not_pending"));
    assert_eq!(
        router.submit(message("900", " ΟΣHeLp   Voz na call "), 2000),
        Err("duplicate")
    );
    assert_eq!(
        router.submit(message("900", "ΟΣhelp games"), 2000),
        Err("conflict")
    );

    let older = "300".parse().unwrap();
    router.submit(message("300", "ΟΣhelp"), 1510).unwrap();
    assert_eq!(wait(&mut router)["request"]["op"], "help.open");
    assert_eq!(router.take_delivery(older), Ok((2, 1000)));
    clock.store(1510, Ordering::SeqCst);
    assert_eq!(router.finish_feedback(older, b"{}\n"), Err("expired"));
}

#[test]
fn wrong_prefix_or_a_reply_without_handoff_cannot_authorize_an_action() {
    let (mut router, _) = fixture();
    router.enable_supervised_help();
    router.submit(message("1", "_help"), 1000).unwrap();
    assert_eq!(wait(&mut router)["error"], "unsupported");
    router.submit(message("2", "ΟΣhelp"), 1000).unwrap();
    assert_eq!(wait(&mut router)["request"]["op"], "help.open");
    let id = "2".parse().unwrap();
    assert_eq!(router.finish_feedback(id, b"{}\n"), Err("not_sent"));
    assert_eq!(router.take_delivery(id), Err("not_pending"));
    router.submit(message("3", "ΟΣhelp"), 1000).unwrap();
    assert_eq!(wait(&mut router)["request"]["op"], "help.open");
    router.invalidate_access();
    assert_eq!(
        router.take_delivery("3".parse().unwrap()),
        Err("not_pending")
    );
}
