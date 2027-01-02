//! Fronteira v1 usada pelo ensaio local. Nenhum conteúdo livre vira uma ação.
use super::Check;
use serde::{Deserialize, Serialize};
use std::io::{Read, Write};
use std::os::unix::net::UnixStream;
use std::time::{Duration, Instant};

const LIMIT: usize = 64 * 1024;

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Feedback {
    v: u8,
    op: String,
    pub event_id: String,
    guild_id: String,
    channel_id: String,
    message_id: String,
    actor_id: String,
    protocol: String,
    can_manage: bool,
    remaining_ms: u64,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Reply {
    v: u8,
    event_id: String,
    status: String,
    action: String,
    ephemeral: bool,
    protocol: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Refusal {
    v: u8,
    event_id: String,
    status: String,
    #[serde(alias = "error")]
    code: String,
}

const PROBE: &str = "18446744073709551614";

pub fn ready(conn: UnixStream, deadline: Instant) -> Check<()> {
    let probe = Feedback {
        v: 1,
        op: "feedback.resolve_prompt".into(),
        event_id: PROBE.into(),
        guild_id: "1".into(),
        channel_id: "11".into(),
        message_id: "50".into(),
        actor_id: "12".into(),
        protocol: "42".into(),
        can_manage: false,
        remaining_ms: 500,
    };
    probe.call(conn, deadline).map(|_| ())
}

pub(super) fn remaining(deadline: Instant) -> Check<Duration> {
    let left = deadline.saturating_duration_since(Instant::now());
    if left.as_millis() == 0 {
        return Err("expired");
    }
    Ok(left)
}

impl Feedback {
    pub fn deadline(&self, start: Instant) -> Check<Instant> {
        let identifiers = [
            &self.event_id,
            &self.guild_id,
            &self.channel_id,
            &self.message_id,
            &self.actor_id,
        ];
        if self.v != 1
            || self.op != "feedback.resolve_prompt"
            || self.event_id == PROBE
            || identifiers
                .iter()
                .any(|s| s.starts_with('0') || s.starts_with('+') || s.parse::<u64>().is_err())
            || self.protocol.is_empty()
            || self.protocol.len() > 64
            || !self
                .protocol
                .bytes()
                .all(|x| x.is_ascii_alphanumeric() || x == b'-' || x == b'_')
            || !(1..=3000).contains(&self.remaining_ms)
        {
            return Err("invalid_feedback");
        }
        Ok(start + Duration::from_millis(self.remaining_ms))
    }

    pub fn call(mut self, conn: UnixStream, deadline: Instant) -> Check<Reply> {
        let left = remaining(deadline)?;
        self.remaining_ms = self.remaining_ms.min(left.as_millis() as u64);
        let body = exchange(conn, &self, deadline)?;
        let r: Reply = match serde_json::from_slice(&body) {
            Ok(reply) => reply,
            Err(_) => {
                let error: Refusal =
                    serde_json::from_slice(&body).map_err(|_| "invalid_feedback_reply")?;
                if error.v == 1
                    && error.event_id == self.event_id
                    && error.status == "error"
                    && !error.code.is_empty()
                {
                    return Err(if error.code == "busy" {
                        "busy"
                    } else {
                        "worker_rejected"
                    });
                }
                return Err("invalid_feedback_reply");
            }
        };
        if r.v != 1
            || r.event_id != self.event_id
            || r.protocol != self.protocol
            || !r.ephemeral
            || r.status != "ok"
            || !matches!(
                r.action.as_str(),
                "denied" | "unavailable" | "resolve_confirmation"
            )
            || (!self.can_manage && r.action != "denied")
        {
            return Err("invalid_feedback_reply");
        }
        remaining(deadline)?;
        Ok(r)
    }
}

pub(super) fn exchange(
    mut conn: UnixStream,
    request: &impl Serialize,
    deadline: Instant,
) -> Check<Vec<u8>> {
    let mut payload = serde_json::to_vec(request).map_err(|_| "invalid_request")?;
    payload.push(b'\n');
    if payload.len() > LIMIT {
        return Err("too_large");
    }
    let mut sent = 0;
    while sent < payload.len() {
        conn.set_write_timeout(Some(remaining(deadline)?))
            .map_err(|_| "offline")?;
        let n = conn.write(&payload[sent..]).map_err(|_| "send_failed")?;
        if n == 0 {
            return Err("send_failed");
        }
        sent += n;
    }
    let mut buf = [0u8; 4096];
    let mut body = Vec::new();
    loop {
        conn.set_read_timeout(Some(remaining(deadline)?))
            .map_err(|_| "offline")?;
        let len = conn.read(&mut buf).map_err(|e| match e.kind() {
            std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut => "expired",
            _ => "read_failed",
        })?;
        if len == 0 || body.len() + len > LIMIT {
            return Err("invalid_feedback_reply");
        }
        body.extend_from_slice(&buf[..len]);
        if let Some(pos) = buf[..len].iter().position(|b| *b == b'\n') {
            if pos + 1 != len {
                return Err("invalid_feedback_reply");
            }
            remaining(deadline)?;
            return Ok(body);
        }
    }
}
