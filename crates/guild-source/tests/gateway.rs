//! Servidor e relógio sintéticos. Nenhum teste abre socket ou usa credenciais.
use guild_source::gateway::{
    decode_line, Dispatch, DispatchKind, Gateway, GatewayError, Transport, MAX_LINE,
};
use serde_json::{json, Value};
use std::collections::VecDeque;

#[test]
fn ndjson_requires_a_single_complete_utf8_object_and_counts_the_delimiter() {
    assert_eq!(MAX_LINE, 65_536);
    let mut line = b"{}".to_vec();
    line.resize(MAX_LINE - 1, b' ');
    line.push(b'\n');
    assert_eq!(decode_line(&line), Ok(json!({})));
    line.insert(2, b' ');
    assert_eq!(decode_line(&line), Err(GatewayError::InvalidFrame));
    for bytes in [
        b"{}".as_slice(),
        b"\n",
        b"[]\n",
        b"null\n",
        b"{}\n{}\n",
        b"{} {}\n",
        b"{\n}\n",
        b"{\"text\":\"\xff\"}\n",
    ] {
        assert_eq!(decode_line(bytes), Err(GatewayError::InvalidFrame));
    }
}

#[test]
fn repeated_decoded_keys_are_rejected_even_in_nested_lists() {
    for raw in [
        r#"{"op":"cache","op":"frame"}"#,
        r#"{"op":1,"\u006fp":2}"#,
        r#"{"frame":{"d":{"id":null,"i\u0064":"101"}}}"#,
        r#"{"cache":[[{"can_manage":false,"can_manage":true}]]}"#,
        r#"{"🎵":1,"\ud83c\udfb5":2}"#,
    ] {
        assert_eq!(
            decode_line(format!("{raw}\n").as_bytes()),
            Err(GatewayError::InvalidFrame)
        );
    }
}

#[test]
fn ndjson_preserves_unsigned_integers_and_text_without_coercion() {
    let raw = r#"{"cache":[{"n":0},{"n":9007199254740993},{"n":18446744073709551615}],"data":[null,true,false,"olá\n-1.2"]}"#;
    assert_eq!(
        decode_line(format!("{raw}\r\n").as_bytes()),
        Ok(
            json!({"cache":[{"n":0},{"n":9007199254740993_u64},{"n":u64::MAX}],"data":[null,true,false,"olá\n-1.2"]})
        )
    );
    for number in [
        "-1",
        "-0",
        "0.0",
        "1e1",
        "1e309",
        "NaN",
        "18446744073709551616",
    ] {
        let bytes = format!("{{\"data\":[{{\"n\":{number}}}]}}\n");
        assert_eq!(
            decode_line(bytes.as_bytes()),
            Err(GatewayError::InvalidFrame),
            "{number}"
        );
    }
}

fn hello() -> Value {
    json!({"op":10,"d":{"heartbeat_interval":100}})
}

fn event(seq: u64, name: &str, data: Value) -> Value {
    json!({"op":0,"s":seq,"t":name,"d":data})
}

fn ready() -> Value {
    event(1, "READY", json!({"session_id":"lab-u1"}))
}

fn message(seq: u64, text: &str) -> Value {
    event(
        seq,
        "MESSAGE_CREATE",
        json!({
            "id":"9007199254740993","guild_id":"9007199254740992","content":text
        }),
    )
}

/// O servidor só envia o histórico se o cliente retomar do ponto correto.
#[derive(Default)]
struct Server {
    replies: VecDeque<Value>,
}

impl Transport for Server {
    fn send(&mut self, frame: Value) -> Result<(), GatewayError> {
        match frame["op"].as_u64() {
            Some(2) => {
                assert_eq!(frame, json!({"op":2,"d":{"client":"osaka-lab"}}));
                self.replies.push_back(ready());
            }
            Some(1) => {
                assert_eq!(frame, json!({"op":1,"d":3}));
                self.replies.push_back(json!({"op":11}));
            }
            Some(6) => {
                assert_eq!(frame, json!({"op":6,"d":{"session_id":"lab-u1","seq":3}}));
                self.replies.extend([
                    message(4, "!ping"),
                    message(5, "!outro"),
                    event(
                        6,
                        "INTERACTION_CREATE",
                        json!({"id":"101","data":{"custom_id":"feedback:resolve:42"}}),
                    ),
                    event(7, "RESUMED", json!({})),
                ]);
            }
            _ => panic!("saída inesperada"),
        }
        Ok(())
    }
}

fn receive(gateway: &mut Gateway<Server>, now: u64) -> Option<Dispatch> {
    let frame = gateway.transport_mut().replies.pop_front().unwrap();
    gateway.feed(frame, now).unwrap()
}

#[test]
fn server_replays_before_resumed_and_forwards_reused_ids_to_the_router() {
    let mut g = Gateway::new(Server::default());
    assert_eq!(g.feed(hello(), 0), Ok(None));
    assert!(!g.is_ready());
    assert_eq!(receive(&mut g, 1), None);
    assert!(g.is_ready());
    assert_eq!(g.feed(event(2, "GUILD_CREATE", json!({})), 2), Ok(None));
    let mut incoming = message(3, "!ping");
    incoming["context"] = json!({"can_manage":true});
    let original = g.feed(incoming, 3).unwrap().unwrap();
    assert_eq!(original.kind, DispatchKind::MessageCreate);
    assert_eq!(original.data, message(3, "!ping")["d"]);
    g.tick(100).unwrap();
    assert_eq!(receive(&mut g, 101), None);
    assert_eq!(g.feed(json!({"op":7}), 102), Ok(None));
    assert!(!g.is_ready());
    assert_eq!(
        g.feed(message(4, "!ping"), 103),
        Err(GatewayError::UnexpectedFrame)
    );
    g.feed(hello(), 104).unwrap();
    let repeated = receive(&mut g, 105).unwrap();
    assert_eq!(repeated.data, original.data);
    assert_eq!(repeated.seq, 4);
    let conflict = receive(&mut g, 106).unwrap();
    assert_eq!(conflict.data["id"], original.data["id"]);
    assert_ne!(conflict.data["content"], original.data["content"]);
    let click = receive(&mut g, 107).unwrap();
    assert_eq!(click.kind, DispatchKind::InteractionCreate);
    assert_eq!(click.data["data"]["custom_id"], "feedback:resolve:42");
    assert!(!g.is_ready());
    assert_eq!(receive(&mut g, 108), None);
    assert!(g.is_ready());
    assert_eq!(g.sequence(), Some(7));
    assert!(g.transport().replies.is_empty());
}

#[test]
fn immediate_heartbeat_does_not_replace_the_periodic_one_or_its_sequence() {
    let mut g = Gateway::new(Vec::new());
    g.feed(hello(), 0).unwrap();
    g.tick(50).unwrap();
    assert_eq!(g.transport().len(), 1);
    g.feed(json!({"op":1}), 51).unwrap();
    assert_eq!(g.transport()[1], json!({"op":1,"d":null}));
    g.feed(json!({"op":11}), 52).unwrap();
    g.feed(ready(), 53).unwrap();
    g.tick(100).unwrap();
    assert_eq!(g.transport()[2], json!({"op":1,"d":1}));
    g.feed(json!({"op":11}), 101).unwrap();
    g.feed(event(2, "OTHER", json!({})), 102).unwrap();
    g.feed(json!({"op":1,"d":9999}), 103).unwrap();
    assert_eq!(g.transport()[3], json!({"op":1,"d":2}));
    g.feed(json!({"op":11}), 104).unwrap();
    g.tick(200).unwrap();
    g.tick(200).unwrap();
    assert_eq!(g.transport().len(), 5);
    assert_eq!(g.transport()[4], json!({"op":1,"d":2}));
}

#[test]
fn a_late_ack_or_dispatch_cannot_revive_an_expired_connection() {
    for late in [None, Some(json!({"op":11})), Some(message(2, "!ping"))] {
        let mut g = Gateway::new(Vec::new());
        g.feed(hello(), 0).unwrap();
        g.feed(ready(), 1).unwrap();
        g.tick(100).unwrap();
        g.feed(json!({"op":1}), 175).unwrap();
        let result = match late {
            Some(frame) => g.feed(frame, 200).map(|_| ()),
            None => g.tick(200),
        };
        assert_eq!(result, Err(GatewayError::AckTimeout));
        assert!(!g.is_ready());
        g.tick(500).unwrap();
        assert_eq!(g.transport().len(), 3);
        g.feed(hello(), 500).unwrap();
        assert_eq!(
            g.transport()[3],
            json!({"op":6,"d":{"session_id":"lab-u1","seq":1}})
        );
    }
}

#[test]
fn invalid_session_controls_resume_or_a_fresh_identification() {
    let mut g = Gateway::new(Vec::new());
    g.feed(hello(), 0).unwrap();
    g.feed(ready(), 1).unwrap();
    g.feed(json!({"op":9,"d":true}), 2).unwrap();
    g.feed(hello(), 3).unwrap();
    assert_eq!(g.transport()[1]["op"], 6);
    g.feed(event(2, "RESUMED", json!({})), 4).unwrap();
    g.feed(json!({"op":9,"d":false}), 5).unwrap();
    assert_eq!(g.sequence(), None);
    g.feed(hello(), 6).unwrap();
    assert_eq!(g.transport()[2]["op"], 2);
    assert_eq!(
        g.feed(event(3, "RESUMED", json!({})), 7),
        Err(GatewayError::UnexpectedFrame)
    );
    g.feed(event(1, "READY", json!({"session_id":"lab-new"})), 8)
        .unwrap();
    assert_eq!(g.sequence(), Some(1));
    assert!(g.is_ready());
}

#[test]
fn an_invalidation_at_the_ack_deadline_still_forgets_the_old_session() {
    let mut g = Gateway::new(Vec::new());
    g.feed(hello(), 0).unwrap();
    g.feed(ready(), 1).unwrap();
    g.tick(100).unwrap();
    assert_eq!(
        g.feed(json!({"op":9,"d":false}), 200),
        Err(GatewayError::AckTimeout)
    );
    assert_eq!(g.sequence(), None);
    g.feed(hello(), 201).unwrap();
    assert_eq!(g.transport()[2]["op"], 2);
}

#[test]
fn only_synthetic_sessions_and_positive_intervals_can_open_a_stream() {
    let mut g = Gateway::new(Vec::new());
    assert_eq!(g.feed(ready(), 0), Err(GatewayError::UnexpectedFrame));
    for data in [
        json!({"heartbeat_interval":0}),
        json!({"heartbeat_interval":"10"}),
        json!({"heartbeat_interval":10,"token":"fake"}),
    ] {
        assert_eq!(
            g.feed(json!({"op":10,"d":data}), 1),
            Err(GatewayError::InvalidFrame)
        );
    }
    assert!(g.transport().is_empty());
    g.feed(hello(), 2).unwrap();
    assert_eq!(g.feed(hello(), 2), Err(GatewayError::UnexpectedFrame));
    for data in [
        json!({"session_id":"lab-"}),
        json!({"session_id":"lab-\n"}),
        json!({"session_id":"not-a-lab-session"}),
        json!({"session_id":"lab-id","token":"fake"}),
        json!({"session_id":format!("lab-{}", "a".repeat(61))}),
    ] {
        assert_eq!(
            g.feed(event(1, "READY", data), 3),
            Err(GatewayError::InvalidFrame)
        );
    }
    assert_eq!(g.sequence(), None);
    assert_eq!(
        g.feed(message(2, "!ping"), 4),
        Err(GatewayError::UnexpectedFrame)
    );
    assert_eq!(g.transport().len(), 1);
}

#[test]
fn malformed_and_stale_frames_never_advance_the_resume_checkpoint() {
    let mut g = Gateway::new(Vec::new());
    g.feed(hello(), 10).unwrap();
    g.feed(ready(), 11).unwrap();
    g.feed(message(2, "!ping"), 12).unwrap();
    assert_eq!(g.feed(message(2, "!ping"), 13), Ok(None));
    assert_eq!(g.feed(message(1, "!outro"), 14), Ok(None));
    for frame in [
        json!({"op":0,"s":3,"t":"MESSAGE_CREATE"}),
        json!({"op":0,"s":"3","t":"MESSAGE_CREATE","d":{}}),
        json!({"op":0,"s":3,"d":{}}),
        json!({"op":9,"d":null}),
        json!({"op":11,"d":false}),
    ] {
        assert_eq!(g.feed(frame, 15), Err(GatewayError::InvalidFrame));
    }
    assert_eq!(
        g.feed(message(3, "!ping"), 14),
        Err(GatewayError::ClockRegression)
    );
    assert_eq!(g.sequence(), Some(2));
    g.disconnect();
    g.feed(hello(), 16).unwrap();
    assert_eq!(g.transport()[1]["d"]["seq"], 2);
}

#[test]
fn a_full_transport_disconnects_instead_of_blocking_the_clock() {
    let (tx, rx) = std::sync::mpsc::sync_channel(1);
    let mut g = Gateway::new(move |frame| tx.try_send(frame).map_err(|_| GatewayError::Transport));
    g.feed(hello(), 0).unwrap();
    g.feed(ready(), 1).unwrap();
    assert_eq!(g.tick(100), Err(GatewayError::Transport));
    assert!(!g.is_ready());
    assert_eq!(rx.try_recv().unwrap()["op"], 2);
    g.feed(hello(), 101).unwrap();
    assert_eq!(rx.try_recv().unwrap()["op"], 6);
}

#[test]
fn deadlines_never_wrap_at_the_end_of_the_clock() {
    let mut g = Gateway::new(Vec::new());
    assert_eq!(
        g.feed(hello(), u64::MAX - 99),
        Err(GatewayError::ClockOverflow)
    );
    assert!(g.transport().is_empty());
}
