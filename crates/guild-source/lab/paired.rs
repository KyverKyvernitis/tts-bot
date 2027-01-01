//! Na cópia conjunta de #56 e #59, instalar como examples/gateway_pair.rs.
//! O alvo da branch isolada continua independente de bot::legacy.
#![forbid(unsafe_code)]
use bot::legacy::{FeedbackRequest, LegacyBridge, Pending};
use guild_source::{
    gateway::{decode_line, Gateway},
    hybrid::Hybrid,
    pool::GuildPool,
    MongoSource,
};
use osaka_store::GuildId;
use serde_json::{json, Value};
use std::{
    env,
    sync::mpsc,
    thread,
    time::{Duration, Instant},
};

const TRACE: &[u8] = include_bytes!("../lab/hybrid.ndjson");
const CASES: &[u8] = include_bytes!("../../bot/tests/legacy_gateway.ndjson");

fn rows(input: &[u8]) -> Vec<Value> {
    input
        .split_inclusive(|b| *b == b'\n')
        .map(|row| decode_line(row).unwrap())
        .collect()
}

struct Receiver {
    start: Instant,
    gateway: Gateway<Vec<Value>>,
    hybrid: Hybrid<MongoSource>,
    seq: u64,
}

impl Receiver {
    fn now(&self) -> u64 {
        self.start.elapsed().as_millis() as u64
    }

    fn dispatch(&mut self, mut frame: Value) -> Result<(), &'static str> {
        self.seq += 1;
        frame["s"] = json!(self.seq);
        let now = self.now();
        let event = self.gateway.feed(frame, now).unwrap().unwrap();
        self.hybrid.submit(event, now + 1500)
    }

    fn ready(&mut self) -> Value {
        let end = self.now() + 3000;
        loop {
            let now = self.now();
            assert!(now < end);
            self.gateway.tick(now).unwrap();
            if let Some(output) = self.hybrid.poll() {
                return output;
            }
            thread::sleep(Duration::from_micros(100));
        }
    }

    fn beat(&mut self) {
        self.gateway.feed(json!({"op":1}), self.now()).unwrap();
        assert_eq!(
            self.gateway.transport_mut().pop().unwrap(),
            json!({"op":1,"d":self.seq})
        );
        self.gateway.feed(json!({"op":11}), self.now()).unwrap();
    }

    fn ping(&mut self, mut frame: Value, id: &str, ephemeral: bool) {
        frame["d"]["id"] = json!(id);
        self.dispatch(frame).unwrap();
        let output = self.ready();
        assert_eq!(output["event_id"], id);
        assert_eq!(output["result"]["route"], "ping");
        assert_eq!(output["result"]["ephemeral"], ephemeral);
        assert_eq!(output["result"]["actions"][1]["flags"], 32768);
        assert!(output.get("request").is_none());
    }
}

fn main() {
    let mut args = env::args_os().skip(1);
    let port = args.next().unwrap().to_str().unwrap().parse().unwrap();
    let socket = args.next().unwrap();
    assert!(args.next().is_none());
    let source = MongoSource::loopback(port).unwrap();
    let pool = GuildPool::new(2, 16, 4, move |_| source.clone()).unwrap();
    let bridge = (socket != "--fixtures").then(|| LegacyBridge::new(socket, 8).unwrap());
    let start = Instant::now();
    let mut receiver = Receiver {
        start,
        gateway: Gateway::new(Vec::new()),
        hybrid: Hybrid::new(pool, "10".parse().unwrap(), move || {
            start.elapsed().as_millis() as u64
        }),
        seq: 1,
    };
    let script = rows(TRACE);
    let mut hello = script[0]["frame"].clone();
    hello["d"]["heartbeat_interval"] = json!(60000);
    receiver.gateway.feed(hello, 0).unwrap();
    receiver
        .gateway
        .feed(script[1]["frame"].clone(), 0)
        .unwrap();
    receiver
        .hybrid
        .cache(serde_json::from_value(script[2]["cache"].clone()).unwrap())
        .unwrap();
    receiver.ping(script[3]["frame"].clone(), "100", false);
    if let Some(bridge) = &bridge {
        assert_eq!(bridge.stats().attempts, 0);
    }

    // Um único consumidor de resultados fora da recepção e dos workers MongoDB.
    let (send, pending) = mpsc::sync_channel::<(GuildId, Pending)>(8);
    let (done, replies) = mpsc::sync_channel(8);
    let collector = thread::spawn(move || {
        for (expected, task) in pending {
            done.send((expected, task.wait())).unwrap();
        }
    });
    let mut actions = Vec::new();
    for (i, mut fixture) in rows(CASES).into_iter().enumerate() {
        let mut access = script[2]["cache"].clone();
        let mut click = script[4]["frame"].clone();
        for field in ["guild_id", "channel_id"] {
            access[field] = fixture[field].clone();
            click["d"][field] = fixture[field].clone();
        }
        access["actor_id"] = fixture["actor_id"].clone();
        access["manage_threads"] = fixture["can_manage"].clone();
        access["card"] = json!({"message_id":fixture["message_id"],"protocol":fixture["protocol"]});
        receiver
            .hybrid
            .cache(serde_json::from_value(access).unwrap())
            .unwrap();
        click["d"]["id"] = fixture["event_id"].clone();
        click["d"]["member"]["user"]["id"] = fixture["actor_id"].clone();
        click["d"]["message"]["id"] = fixture["message_id"].clone();
        click["d"]["data"]["custom_id"] = json!(format!(
            "feedback:resolve:{}",
            fixture["protocol"].as_str().unwrap()
        ));
        receiver.dispatch(click.clone()).unwrap();
        let output = receiver.ready();
        let request = &output["request"];
        let remaining = request["remaining_ms"].as_u64().unwrap();
        assert!((1..=1500).contains(&remaining));
        fixture["remaining_ms"] = json!(remaining);
        assert_eq!(*request, fixture);
        let expected: GuildId = output["event_id"].as_str().unwrap().parse().unwrap();
        let bytes = format!("{request}\n");
        let prompt = FeedbackRequest::parse(bytes.as_bytes()).unwrap();
        if let Some(bridge) = &bridge {
            send.try_send((expected, bridge.submit(prompt).unwrap()))
                .unwrap();
        } else {
            use std::io::Write;
            // Prova do contrato sem socket. A bancada lê o pedido e injeta
            // na entrada em memória de Server.receive da #59.
            print!("{bytes}");
            std::io::stdout().flush().unwrap();
        }
        assert_eq!(receiver.dispatch(click), Err("duplicate"));
        receiver.beat();
        // Não é preciso receber a resposta de 101 para atender o slash.
        if i == 0 {
            receiver.ping(script[5]["frame"].clone(), "120", true);
        }
        let mut line = Vec::new();
        if bridge.is_some() {
            let (key, action) = replies.recv_timeout(Duration::from_secs(3)).unwrap();
            assert_eq!(key, expected);
            line = serde_json::to_vec(&action.unwrap()).unwrap();
            line.push(b'\n');
        } else {
            use std::io::{BufRead, Read};
            std::io::stdin()
                .lock()
                .take(65537)
                .read_until(b'\n', &mut line)
                .unwrap();
        }
        let response = receiver.hybrid.finish_feedback(expected, &line).unwrap();
        assert_eq!(response["result"]["ephemeral"], true);
        assert_eq!(
            receiver.hybrid.finish_feedback(expected, &line),
            Err("not_pending")
        );
        actions.push(response["result"]["action"].clone());
    }
    drop(send);
    collector.join().unwrap();
    assert_eq!(
        actions,
        [
            "resolve_confirmation",
            "denied",
            "unavailable",
            "unavailable",
            "resolve_confirmation",
            "unavailable",
            "resolve_confirmation",
            "unavailable"
        ]
    );
    if let Some(bridge) = &bridge {
        assert_eq!(bridge.stats().attempts, 8);
    }
    println!(
        "{}",
        json!({"pid":std::process::id(),"bridge":bridge.as_ref().map(LegacyBridge::stats),"actions":actions,
        "pings":2,"duplicates":8,"heartbeats":8})
    );
}
