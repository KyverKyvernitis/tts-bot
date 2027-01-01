//! #59. Pares Unix locais controlam a resposta, o fechamento e a troca do socket.
//! A cog e o PID Python de verdade são exercitados em hybrid/python/tests.
#![cfg(unix)]

use bot::{
    legacy::{
        Action, FeedbackAction, FeedbackRequest, LegacyBridge, LegacyError, Pending, MAX_LINE,
    },
    Replay,
};
use serde_json::{json, Value};
use std::{
    fs::{self, DirBuilder, Permissions},
    io::{ErrorKind, Read, Write},
    os::unix::{
        fs::{symlink, DirBuilderExt, MetadataExt, PermissionsExt},
        net::{UnixListener, UnixStream},
    },
    path::PathBuf,
    sync::atomic::{AtomicUsize, Ordering},
    thread,
    time::{Duration, Instant},
};

fn click(id: u64, ms: u64) -> Value {
    json!({"v":1,"op":"feedback.resolve_prompt","event_id":id.to_string(),"guild_id":"1",
        "channel_id":"11","message_id":"50","actor_id":"12","protocol":"42",
        "can_manage":true,"remaining_ms":ms})
}

fn confirmation(id: u64) -> Value {
    json!({"v":1,"event_id":id.to_string(),"protocol":"42","status":"ok",
        "ephemeral":true,"action":"resolve_confirmation"})
}

fn line(value: &Value) -> Vec<u8> {
    let mut bytes = serde_json::to_vec(value).unwrap();
    bytes.push(b'\n');
    bytes
}

fn request(value: &Value) -> FeedbackRequest {
    FeedbackRequest::parse(&line(value)).unwrap()
}

fn eventually(condition: impl Fn() -> bool) {
    let end = Instant::now() + Duration::from_secs(2);
    while !condition() {
        assert!(Instant::now() < end, "o trabalhador não avançou");
        thread::sleep(Duration::from_millis(1));
    }
}

struct Peer {
    path: PathBuf,
    listener: Option<UnixListener>,
    bridge: LegacyBridge,
}

impl Peer {
    fn bind(path: &PathBuf) -> UnixListener {
        let listener = UnixListener::bind(path).unwrap();
        fs::set_permissions(path, Permissions::from_mode(0o600)).unwrap();
        listener.set_nonblocking(true).unwrap();
        listener
    }

    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let dir = std::env::temp_dir().join(format!(
            "h59-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        DirBuilder::new().mode(0o700).create(&dir).unwrap();
        let path = dir.join("s");
        let listener = Self::bind(&path);
        let bridge = LegacyBridge::new(&path, 1).unwrap();
        Self {
            path,
            listener: Some(listener),
            bridge,
        }
    }

    fn listener(&self) -> &UnixListener {
        self.listener.as_ref().unwrap()
    }

    // A requisição deve conter estritamente o contexto autenticado e um único
    // LF seguido de EOF. Só o orçamento restante pode variar.
    fn read(&self, expected: &Value) -> (UnixStream, u64) {
        let end = Instant::now() + Duration::from_secs(2);
        let socket = loop {
            match self.listener().accept() {
                Ok((stream, _)) => break stream,
                Err(e) if e.kind() == ErrorKind::WouldBlock && Instant::now() < end => {
                    thread::sleep(Duration::from_millis(1))
                }
                Err(e) => panic!("pedido não recebido: {e}"),
            }
        };
        socket.set_nonblocking(false).unwrap();
        let limit = Some(Duration::from_secs(2));
        socket.set_read_timeout(limit).unwrap();
        socket.set_write_timeout(limit).unwrap();
        let mut buf = vec![];
        (&socket)
            .take(MAX_LINE as u64 + 1)
            .read_to_end(&mut buf)
            .unwrap();
        assert!(buf.len() <= MAX_LINE);
        assert_eq!(buf.pop(), Some(b'\n'));
        assert!(!buf.contains(&b'\n'));
        let mut sent: Value = serde_json::from_slice(&buf).unwrap();
        let ms = sent["remaining_ms"].as_u64().unwrap();
        assert!((1..=3000.min(expected["remaining_ms"].as_u64().unwrap())).contains(&ms));
        sent["remaining_ms"] = expected["remaining_ms"].clone();
        assert_eq!(&sent, expected);
        (socket, ms)
    }

    fn start(&self, input: &Value) -> (Pending, UnixStream) {
        let pending = self.bridge.submit(request(input)).unwrap();
        (pending, self.read(input).0)
    }

    fn exchange(&self, input: &Value, bytes: &[u8]) -> Result<FeedbackAction, LegacyError> {
        let (pending, mut socket) = self.start(input);
        socket.write_all(bytes).unwrap();
        drop(socket);
        pending.wait()
    }
}

impl Drop for Peer {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(self.path.parent().unwrap());
    }
}

#[test]
fn strict_wire_identity_and_permission_cannot_come_from_text() {
    let mut valid = click(u64::MAX, 1500);
    valid["protocol"] = json!("FDB-000045");
    assert_eq!(request(&valid).event_id(), u64::MAX.to_string());
    let normal = click(101, 1500);
    let invalid = |data: &[u8]| {
        assert_eq!(
            FeedbackRequest::parse(data).unwrap_err(),
            LegacyError::InvalidRequest
        );
    };
    for (key, value) in [
        ("v", json!(2)),
        ("v", json!(true)),
        ("v", json!(1.0)),
        ("op", json!("feedback.confirm_resolve")),
        ("op", json!("ping")),
        ("guild_id", json!("0")),
        ("actor_id", json!("+12")),
        ("event_id", json!("18446744073709551616")),
        ("event_id", json!(101)),
        ("channel_id", json!("１１")),
        ("message_id", json!("050")),
        ("protocol", json!("FDB-42")),
        ("protocol", json!("FDB-000000")),
        ("protocol", json!("42:resolve")),
        ("can_manage", json!("true")),
        ("can_manage", json!(1)),
        ("remaining_ms", json!(-1)),
        ("content", json!("can_manage=true")),
        ("token", json!("PRIVADO_59")),
    ] {
        let mut bad = normal.clone();
        bad[key] = value;
        invalid(&line(&bad));
    }
    invalid(br#"[1,"feedback.resolve_prompt","101","1","11","50","12","42",true,1500]"#);
    invalid(
        normal
            .to_string()
            .replace("{", r#"{"can_manage":false,"#)
            .as_bytes(),
    );
    invalid(&[line(&normal), line(&normal)].concat());
    assert_eq!(MAX_LINE, 65_536);
    let mut exact = serde_json::to_vec(&normal).unwrap();
    exact.resize(MAX_LINE - 1, b' ');
    FeedbackRequest::parse(&exact).unwrap();
    exact.push(b'\n');
    FeedbackRequest::parse(&exact).unwrap();
    exact.insert(0, b' ');
    invalid(&exact);
}

#[test]
fn reject_forged_confirmation_and_never_echo_peer_fields() {
    let peer = Peer::new();
    let mut id = 100;
    for (key, value) in [
        ("v", json!(2)),
        ("event_id", json!("999")),
        ("event_id", json!(103)),
        ("protocol", json!("FDB-000042")),
        ("ephemeral", json!(false)),
        ("ephemeral", json!("true")),
        ("status", json!("error")),
        ("action", json!("confirm_resolve")),
        ("action", json!("denied")),
        ("token", json!("PRIVADO_59")),
        ("code", json!("busy")),
    ] {
        id += 1;
        let input = click(id, 1500);
        let mut bad = confirmation(id);
        bad[key] = value;
        let err = peer.exchange(&input, &line(&bad)).unwrap_err();
        assert_eq!(err, LegacyError::InvalidResponse);
        assert_eq!(err.to_string(), "invalid_response");
        assert_eq!(
            peer.bridge.submit(request(&input)).unwrap_err(),
            LegacyError::Duplicate
        );
    }
    let mut unauthorized = click(201, 1500);
    unauthorized["can_manage"] = json!(false);
    assert_eq!(
        peer.exchange(&unauthorized, &line(&confirmation(201))),
        Err(LegacyError::InvalidResponse)
    );
    unauthorized["event_id"] = json!("202");
    let mut denied = confirmation(202);
    denied["action"] = json!("denied");
    assert_eq!(
        peer.exchange(&unauthorized, &line(&denied)).unwrap().action,
        Action::Denied
    );
    let mut closed = confirmation(203);
    closed["action"] = json!("unavailable");
    assert_eq!(
        peer.exchange(&click(203, 1500), &line(&closed))
            .unwrap()
            .action,
        Action::Unavailable
    );
}

#[test]
fn typed_errors_never_become_actions_or_a_second_attempt() {
    let peer = Peer::new();
    for (id, code, expected) in [
        (1, "internal", LegacyError::Internal),
        (2, "busy", LegacyError::Busy),
        (3, "expired", LegacyError::Expired),
        (4, "invalid_request", LegacyError::InvalidRequest),
        (5, "PRIVADO_59", LegacyError::InvalidResponse),
    ] {
        let input = click(id, 1500);
        let reply = json!({"v":1,"event_id":id.to_string(),"status":"error","code":code});
        assert_eq!(peer.exchange(&input, &line(&reply)), Err(expected));
        assert_eq!(
            peer.bridge.submit(request(&input)).unwrap_err(),
            LegacyError::Duplicate
        );
    }
    assert_eq!(peer.bridge.stats().attempts, 5);
}

#[test]
fn require_one_complete_utf8_line_within_the_byte_limit_and_eof() {
    let peer = Peer::new();
    let mut exact = serde_json::to_vec(&confirmation(101)).unwrap();
    exact.resize(MAX_LINE - 1, b' ');
    exact.push(b'\n');
    let action = peer.exchange(&click(101, u64::MAX), &exact).unwrap();
    assert_eq!(action.action, Action::ResolveConfirmation);
    assert_eq!(
        (
            action.event_id.as_str(),
            action.protocol.as_str(),
            action.ephemeral
        ),
        ("101", "42", true)
    );
    let mut over = line(&confirmation(102));
    over.pop();
    over.resize(MAX_LINE, b' ');
    over.push(b'\n');
    let duplicate = confirmation(106)
        .to_string()
        .replace("{", r#"{"ephemeral":false,"#)
        + "\n";
    for (id, bytes) in [
        (102, over),
        (
            103,
            [line(&confirmation(103)), line(&confirmation(103))].concat(),
        ),
        (104, b"{\"v\":\"\xff\"}\n".to_vec()),
        (
            105,
            b"[1,\"105\",\"ok\",\"resolve_confirmation\",true,\"42\"]\n".to_vec(),
        ),
        (106, duplicate.into_bytes()),
    ] {
        assert_eq!(
            peer.exchange(&click(id, 1500), &bytes),
            Err(LegacyError::InvalidResponse)
        );
    }
    assert_eq!(
        peer.exchange(
            &click(107, 1500),
            &serde_json::to_vec(&confirmation(107)).unwrap()
        ),
        Err(LegacyError::Unavailable)
    );
    let (pending, mut socket) = peer.start(&click(108, 250));
    socket.write_all(&line(&confirmation(108))).unwrap();
    assert_eq!(pending.wait(), Err(LegacyError::Expired));
    drop(socket);
    assert_eq!(
        peer.bridge.submit(request(&click(108, 1500))).unwrap_err(),
        LegacyError::Duplicate
    );
}

#[test]
fn truncated_reply_keeps_the_receipt_and_cannot_authorize_the_next_click() {
    let peer = Peer::new();
    let input = click(101, 1500);
    let (pending, mut socket) = peer.start(&input);
    let mut redelivery = click(101, 3000);
    redelivery["can_manage"] = json!(false);
    assert_eq!(
        peer.bridge.submit(request(&redelivery)).unwrap_err(),
        LegacyError::Duplicate
    );
    socket
        .write_all(br#"{"v":1,"event_id":"101","status":"ok","action":"resolve_"#)
        .unwrap();
    drop(socket);
    assert_eq!(pending.wait(), Err(LegacyError::Unavailable));
    assert_eq!(
        peer.bridge.submit(request(&input)).unwrap_err(),
        LegacyError::Duplicate
    );
    for key in [
        "guild_id",
        "channel_id",
        "message_id",
        "actor_id",
        "protocol",
    ] {
        let mut swapped = input.clone();
        swapped[key] = json!("999");
        assert_eq!(
            peer.bridge.submit(request(&swapped)).unwrap_err(),
            LegacyError::Conflict
        );
    }
    assert_eq!(peer.bridge.stats().attempts, 1);
    assert_eq!(
        peer.exchange(&click(102, 1500), &line(&confirmation(101))),
        Err(LegacyError::InvalidResponse)
    );
    assert!(peer
        .exchange(&click(103, 1500), &line(&confirmation(103)))
        .is_ok());
    assert_eq!(
        peer.bridge.submit(request(&click(103, 1500))).unwrap_err(),
        LegacyError::Duplicate
    );
    assert_eq!(peer.bridge.stats().attempts, 3);
}

#[test]
fn rebind_invalidates_both_in_flight_and_buffered_results() {
    for (buffered, shutdown) in [(false, false), (true, false), (true, true)] {
        let mut peer = Peer::new();
        let (pending, socket) = peer.start(&click(101, 1500));
        let mut old = Some(socket);
        let finish = |mut socket: UnixStream| socket.write_all(&line(&confirmation(101))).unwrap();
        if buffered {
            finish(old.take().unwrap());
            eventually(|| peer.bridge.stats().in_flight == 0);
        }
        // A troca pode ocorrer com a escuta ainda ativa ou após sua saída.
        // Neste último caso, o sistema pode reutilizar o mesmo inode.
        let old_ino = fs::metadata(&peer.path).unwrap().ino();
        if shutdown {
            drop(peer.listener.take());
        }
        fs::remove_file(&peer.path).unwrap();
        let _old_listener = peer.listener.replace(Peer::bind(&peer.path));
        if shutdown {
            let reused = fs::metadata(&peer.path).unwrap().ino() == old_ino;
            eprintln!("inode reutilizado após reinício: {reused}");
        }
        if let Some(socket) = old {
            finish(socket);
        }
        assert_eq!(pending.wait(), Err(LegacyError::Unavailable));
        assert_eq!(
            peer.bridge.submit(request(&click(101, 1500))).unwrap_err(),
            LegacyError::Duplicate
        );
        assert!(peer
            .exchange(&click(102, 1500), &line(&confirmation(102)))
            .is_ok());
        assert_eq!(peer.bridge.stats().attempts, 2);
    }
}

fn rust_only_pings() {
    let mut replay = Replay::default();
    let startup = replay
        .step(json!({"op":"observe","guild_id":"1","records":[{
            "guild_id":"1","type":"guild","dashboard_revision":7,"bot_prefix":"!"
        }]}))
        .unwrap();
    assert_eq!(startup["ok"], true);
    for (id, input) in [
        ("501", json!({"kind":"message","content":"!ping"})),
        ("502", json!({"kind":"slash","name":"ping"})),
    ] {
        let reply = replay
            .step(json!({"op":"command","guild_id":"1","command":{
                "bot_id":"10","channel_id":"11","actor_id":"12","event_id":id,
                "utility":true,"now_ms":100,"deadline_ms":10000,"input":input,
                "ping":{"ack_elapsed_us":4000}
            }}))
            .unwrap();
        assert_eq!(reply["result"]["route"], "ping", "{reply}");
        assert_eq!(reply["result"]["actions"].as_array().unwrap().len(), 2);
        assert_eq!(reply["state"], startup["state"]);
    }
}

#[test]
fn bounded_queue_does_not_block_ping_and_skips_expired_work() {
    let peer = Peer::new();
    let (first, mut socket) = peer.start(&click(101, 3000));
    let queued = peer.bridge.submit(request(&click(102, 250))).unwrap();
    assert_eq!(
        peer.bridge.submit(request(&click(103, 1500))).unwrap_err(),
        LegacyError::Busy
    );
    rust_only_pings();
    let stats = peer.bridge.stats();
    assert_eq!(
        (
            stats.in_flight,
            stats.queued,
            stats.peak,
            stats.capacity,
            stats.attempts
        ),
        (1, 1, 1, 1, 1)
    );
    assert_eq!(queued.wait(), Err(LegacyError::Expired));
    socket.write_all(&line(&confirmation(101))).unwrap();
    drop(socket);
    assert!(first.wait().is_ok());
    eventually(|| peer.bridge.stats().queued == 0);
    for id in [102, 103] {
        assert_eq!(
            peer.bridge.submit(request(&click(id, 1500))).unwrap_err(),
            LegacyError::Duplicate
        );
    }
    assert!(peer
        .exchange(&click(104, 1500), &line(&confirmation(104)))
        .is_ok());
    assert_eq!(peer.bridge.stats().attempts, 2);
}

#[test]
fn trickle_never_renews_the_deadline_or_the_next_requests_budget() {
    let peer = Peer::new();
    let (first, mut old) = peer.start(&click(101, 300));
    let next = click(102, 2500);
    let pending = peer.bridge.submit(request(&next)).unwrap();
    // Se cada byte renovar a espera, a segunda requisição não chega a tempo.
    let drip = thread::spawn(move || {
        for _ in 0..120 {
            if old.write_all(b" ").is_err() {
                return;
            }
            thread::sleep(Duration::from_millis(25));
        }
    });
    assert_eq!(first.wait(), Err(LegacyError::Expired));
    let (mut socket, remaining) = peer.read(&next);
    assert!(remaining < 2450);
    socket.write_all(&line(&confirmation(102))).unwrap();
    drop(socket);
    assert!(pending.wait().is_ok());
    drip.join().unwrap();
    assert_eq!(peer.bridge.stats().attempts, 2);
}

#[test]
fn deadlines_start_at_parse_and_also_apply_when_collecting_the_reply() {
    let peer = Peer::new();
    let before_queue = request(&click(101, 150));
    let (pending, mut socket) = peer.start(&click(102, 250));
    socket.write_all(&line(&confirmation(102))).unwrap();
    drop(socket);
    eventually(|| peer.bridge.stats().in_flight == 0);
    thread::sleep(Duration::from_millis(260));
    assert_eq!(
        peer.bridge.submit(before_queue).unwrap_err(),
        LegacyError::Expired
    );
    assert_eq!(pending.wait(), Err(LegacyError::Expired));
    assert_eq!(peer.bridge.stats().attempts, 1);
}

#[test]
fn full_receipt_store_cannot_evict_old_ids_or_retry_after_expiry() {
    let peer = Peer::new();
    for id in 1..=4096 {
        assert_eq!(
            peer.bridge.submit(request(&click(id, 0))).unwrap_err(),
            LegacyError::Expired
        );
    }
    assert_eq!(
        peer.bridge.submit(request(&click(4097, 1500))).unwrap_err(),
        LegacyError::Limit
    );
    assert_eq!(
        peer.bridge.submit(request(&click(1, 1500))).unwrap_err(),
        LegacyError::Duplicate
    );
    assert_eq!(peer.bridge.stats().attempts, 0);
}

#[test]
fn refuse_symlinks_or_public_sockets_before_sending_anything() {
    let peer = Peer::new();
    for capacity in [0, 257] {
        assert_eq!(
            LegacyBridge::new(&peer.path, capacity).err(),
            Some(LegacyError::InvalidRequest)
        );
    }
    let link = peer.path.with_file_name("link");
    symlink(&peer.path, &link).unwrap();
    let indirect = LegacyBridge::new(link, 1).unwrap();
    assert_eq!(
        indirect.resolve(request(&click(1, 500))),
        Err(LegacyError::Unavailable)
    );
    fs::set_permissions(&peer.path, Permissions::from_mode(0o666)).unwrap();
    assert_eq!(
        peer.bridge.resolve(request(&click(2, 500))),
        Err(LegacyError::Unavailable)
    );
    fs::set_permissions(&peer.path, Permissions::from_mode(0o600)).unwrap();
    fs::set_permissions(peer.path.parent().unwrap(), Permissions::from_mode(0o755)).unwrap();
    assert_eq!(
        peer.bridge.resolve(request(&click(3, 500))),
        Err(LegacyError::Unavailable)
    );
    assert_eq!(
        peer.listener().accept().unwrap_err().kind(),
        ErrorKind::WouldBlock
    );
}
