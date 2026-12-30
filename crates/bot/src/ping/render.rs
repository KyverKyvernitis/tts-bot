//! Components V2 do ping. Todas as leituras vêm do receptor do ensaio.
use serde::{Deserialize, Deserializer};
use serde_json::{json, Value};

const STYLES: [(&str, &str, u32); 4] = [
    ("🟢", "Tudo normal por aqui", 0x2ecc71),
    ("🟡", "Meio Instável", 0xf1c40f),
    ("🟠", "Instável", 0xe67e22),
    ("🔴", "Instável", 0xe74c3c),
];

#[derive(Deserialize)]
#[serde(try_from = "String")]
enum VoiceClient {
    Connected,
    Disconnected,
    Missing,
    CheckFailed,
}

impl TryFrom<String> for VoiceClient {
    type Error = &'static str;

    fn try_from(value: String) -> Result<Self, Self::Error> {
        match value.as_str() {
            "connected" => Ok(Self::Connected),
            "disconnected" => Ok(Self::Disconnected),
            "missing" => Ok(Self::Missing),
            "error" => Ok(Self::CheckFailed),
            _ => Err("estado de voz desconhecido"),
        }
    }
}

// O monitor pode fornecer uma chave nula. Só a ausência permite recorrer
// à leitura alternativa, assim como no dict.get da implementação Python.
fn present<'de, T: Deserialize<'de>, D: Deserializer<'de>>(d: D) -> Result<Option<T>, D::Error> {
    T::deserialize(d).map(Some)
}

#[derive(Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub(super) struct Metrics {
    websocket_ms: Option<f64>,
    #[serde(deserialize_with = "present")]
    event_loop_ms: Option<Option<f64>>,
    fallback_event_loop_ms: Option<f64>,
    #[serde(deserialize_with = "present")]
    mongo_ok: Option<Option<bool>>,
    settings_db: bool,
    #[serde(deserialize_with = "present")]
    healthy: Option<Option<bool>>,
    ready: Option<bool>,
    closed: Option<bool>,
    critical_failed: bool,
    started_at_ms: Option<u64>,
    rss_bytes: Option<u64>,
    cpu_percent: Option<f64>,
    guild_count: u64,
    shard_count: Option<i64>,
    shard_id: Option<i64>,
    voice_clients: Vec<VoiceClient>,
    avatar_url: Option<String>,
}

impl Metrics {
    fn health(&self, uptime: Option<u64>) -> (Option<bool>, Option<bool>) {
        let database = match self.mongo_ok {
            Some(ok) => Some(ok.unwrap_or(false)),
            None if self.settings_db => None,
            None => Some(false),
        };
        let healthy = match (self.ready, self.closed, database) {
            (Some(ready), Some(closed), Some(ok)) => {
                let starting = !ready && uptime.unwrap_or(0) < 120;
                Some(starting || (ready && !closed && ok && !self.critical_failed))
            }
            _ => self.healthy.map(Option::unwrap_or_default),
        };
        (database, healthy)
    }

    fn voice_summary(&self) -> String {
        // No Python, um cliente sem is_connected conta. Uma exceção na
        // consulta não conta, assim como um cliente desconectado.
        let connected = self
            .voice_clients
            .iter()
            .filter(|v| matches!(v, VoiceClient::Connected | VoiceClient::Missing))
            .count();
        let mut line = format!(
            "🌐 **Servidores:** `{}` • `{connected}` usando o bot em call",
            self.guild_count
        );
        if let Some(total) = self.shard_count.filter(|&n| n > 1) {
            let number = self.shard_id.unwrap_or(0).max(0) as u64 + 1;
            line.push_str(&format!(" • 🧩 **Shard** `{number}/{total}`"));
        }
        line
    }
}

fn duration(mut seconds: u64) -> String {
    let mut parts = Vec::new();
    for (unit, label) in [(86_400, "d"), (3_600, "h"), (60, "m"), (1, "s")] {
        let count = seconds / unit;
        seconds %= unit;
        if count > 0 || (unit == 1 && parts.is_empty()) {
            parts.push(format!("{count}{label}"));
        }
    }
    parts.join(" ")
}

fn measurement(value: Option<f64>) -> Option<f64> {
    value
        .filter(|n| n.is_finite())
        .map(|n| if n > 0.0 { n } else { 0.0 })
}

fn latency(value: Option<f64>, limits: [f64; 3]) -> (String, usize) {
    let Some(ms) = measurement(value) else {
        return ("`indisponível`".into(), 0);
    };
    // Cor e aviso usam a medida original, antes do arredondamento para exibição.
    let level = limits.partition_point(|&limit| ms >= limit);
    let mut text = format!("`{ms:.0} ms`");
    if level > 0 {
        text.push(' ');
        text.push_str(STYLES[level].0);
    }
    (text, level)
}

fn status(database: Option<bool>, healthy: Option<bool>, levels: [usize; 3]) -> (String, u32) {
    let [response, ping, event_loop] = levels;
    let worst = response.max(ping).max(event_loop);
    let (level, detail) = if database == Some(false) {
        (3, "\n-# DB off".into())
    } else if healthy == Some(false) {
        (3, "\n-# Falha interna detectada".into())
    } else if worst == 0 {
        (0, String::new())
    } else {
        // Em empate, a ordem da referência é resposta, ping e EventLoop.
        let cause = if response == worst {
            "Tempo de resposta"
        } else if ping == worst {
            "Ping"
        } else {
            "EventLoop"
        };
        let intensity = if worst == 1 { "um pouco alto" } else { "alto" };
        (worst, format!("\n-# {cause} {intensity}"))
    };
    let (icon, label, accent) = STYLES[level];
    (format!("## 🏓 Pong!\n{icon} **{label}**{detail}"), accent)
}

// A miniatura é o único texto externo do painel. Aceitar somente os formatos
// públicos esperados, sem repassar parâmetros de sessão ou endereços livres.
fn avatar(url: &str, bot_id: u64) -> bool {
    let Some(mut path) = url.strip_prefix("https://cdn.discordapp.com/") else {
        return false;
    };
    if let Some((base, query)) = path.split_once('?') {
        let Some(size) = query.strip_prefix("size=") else {
            return false;
        };
        let Ok(n) = size.parse::<u16>() else {
            return false;
        };
        if !n.is_power_of_two() || !(16..=4096).contains(&n) || size != n.to_string() {
            return false;
        }
        path = base;
    }
    if let Some(default) = path.strip_prefix("embed/avatars/") {
        return matches!(default.as_bytes(), [b'0'..=b'5', b'.', b'p', b'n', b'g']);
    }
    let Some((hash, ext)) = path
        .strip_prefix(&format!("avatars/{bot_id}/"))
        .and_then(|file| file.split_once('.'))
    else {
        return false;
    };
    let hash = hash.strip_prefix("a_").unwrap_or(hash);
    matches!(ext, "webp" | "png" | "gif" | "jpg")
        && hash.len() == 32
        && hash.bytes().all(|c| c.is_ascii_hexdigit())
}

fn container(accent: u32, components: Value) -> Value {
    json!([{"type": 17, "accent_color": accent, "spoiler": false, "components": components}])
}

pub(super) fn loading() -> Value {
    container(0x5865f2, json!([{"type": 10, "content": "## 🏓 Medindo…"}]))
}

pub(super) fn panel(m: &Metrics, now_ms: u64, response_ms: f64, bot_id: u64) -> Value {
    let uptime = m
        .started_at_ms
        .map(|start| now_ms.saturating_sub(start) / 1000);
    let (database, healthy) = m.health(uptime);
    // bot.latency vem em segundos. Reproduzir a conversão da referência
    // antes de arredondar, inclusive para meias unidades como 501,5 ms.
    let websocket = m.websocket_ms.map(|ms| ms / 1000.0 * 1000.0);
    let (ping, ws) = latency(websocket, [180.0, 350.0, 700.0]);
    let (response, ack) = latency(Some(response_ms), [700.0, 1300.0, 2500.0]);
    let (lag, event_loop) = latency(
        m.event_loop_ms.unwrap_or(m.fallback_event_loop_ms),
        [80.0, 200.0, 750.0],
    );
    let (title, accent) = status(database, healthy, [ack, ws, event_loop]);
    let text = json!({"type": 10, "content": title});
    let header = match m.avatar_url.as_deref().filter(|url| avatar(url, bot_id)) {
        Some(url) => json!({
            "type": 9, "components": [text],
            "accessory": {
                "type": 11, "spoiler": false, "media": {"url": url}, "description": "Avatar do bot"
            }
        }),
        None => text,
    };
    let db = match database {
        Some(true) => "`on`",
        Some(false) => "`off` 🔴",
        None => "`n/a` ⚪",
    };
    let active = uptime
        .map(duration)
        .unwrap_or_else(|| "indisponível".into());
    let ram = m.rss_bytes.map_or_else(
        || "indisponível".into(),
        |bytes| format!("{:.1} MB", bytes as f64 / 1_048_576.0),
    );
    let cpu =
        measurement(m.cpu_percent).map_or_else(|| "indisponível".into(), |n| format!("{n:.1}%"));
    let voice = m.voice_summary();
    let body = format!(
        "**Conexão**\n📡 **Ping** {ping} · ⚡ **Resposta** {response}\n\
         🔄 **EventLoop** {lag} · 🗄️ **DB** {db}\n\n\
         **Sistema & TTS**\n⏱️ **Ativo** `{active}` · 🧠 **RAM** `{ram}`\n\
         🖥️ **CPU** `{cpu}`\n{voice}"
    );
    container(
        accent,
        json!([
            header,
            {"type": 14, "divider": true, "spacing": 1},
            {"type": 10, "content": body}
        ]),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    fn metrics(fields: Value) -> Metrics {
        serde_json::from_value(fields).unwrap()
    }

    #[test]
    fn thresholds_use_the_unrounded_reading() {
        for (field, limits) in [
            ("websocket_ms", [180, 350, 700]),
            ("response_ms", [700, 1300, 2500]),
            ("event_loop_ms", [80, 200, 750]),
        ] {
            for (level, limit) in limits.into_iter().enumerate() {
                for (delta, expected) in [(-0.1, level), (0.0, level + 1)] {
                    let value = f64::from(limit) + delta;
                    let mut fields = json!({"mongo_ok": true});
                    let mut elapsed = 0.0;
                    if field == "response_ms" {
                        elapsed = value;
                    } else {
                        fields[field] = json!(value);
                    }
                    let view = panel(&metrics(fields), 0, elapsed, 10);
                    assert_eq!(view[0]["accent_color"], STYLES[expected].2);
                }
            }
        }
    }

    #[test]
    fn only_websocket_passes_through_seconds_in_the_metrics() {
        for (ms, socket, lag) in [(501.5, 501, 502), (503.5, 503, 504), (2000.5, 2001, 2000)] {
            let m = metrics(json!({"websocket_ms": ms, "event_loop_ms": ms}));
            let view = panel(&m, 0, 0.0, 10);
            let body = view[0]["components"][2]["content"].as_str().unwrap();
            assert!(body.contains(&format!("**Ping** `{socket} ms`")));
            assert!(body.contains(&format!("**EventLoop** `{lag} ms`")));
        }
    }

    #[test]
    fn voice_states_require_the_exact_string() {
        for invalid in [
            json!({"connected": null}),
            json!("Connected"),
            json!(true),
            Value::Null,
        ] {
            assert!(
                serde_json::from_value::<Metrics>(json!({"voice_clients": [invalid]})).is_err()
            );
        }
    }

    #[test]
    fn detail_prioritizes_health_then_breaks_ties_like_python() {
        let detail = |db, health, levels| status(db, health, levels).0;
        assert!(detail(Some(false), Some(false), [3, 3, 3]).ends_with("DB off"));
        assert!(detail(None, Some(false), [3, 3, 3]).ends_with("Falha interna detectada"));
        assert!(detail(None, None, [1, 1, 1]).ends_with("Tempo de resposta um pouco alto"));
        assert!(detail(None, None, [1, 2, 2]).ends_with("Ping alto"));
        assert!(detail(None, None, [1, 2, 3]).ends_with("EventLoop alto"));
    }

    #[test]
    fn explicit_null_does_not_fall_back_to_older_readings() {
        let mut data = json!({"settings_db": true, "fallback_event_loop_ms": 800.0});
        let before = panel(&metrics(data.clone()), 0, 0.0, 10);
        let body = before[0]["components"][2]["content"].as_str().unwrap();
        assert!(body.contains("`800 ms` 🔴 · 🗄️ **DB** `n/a` ⚪"));
        data["mongo_ok"] = Value::Null;
        data["event_loop_ms"] = Value::Null;
        let after = panel(&metrics(data), 0, 0.0, 10);
        let body = after[0]["components"][2]["content"].as_str().unwrap();
        assert!(body.contains("`indisponível` · 🗄️ **DB** `off` 🔴"));
    }

    #[test]
    fn startup_grace_uses_the_time_of_the_snapshot() {
        let mut m = metrics(json!({
            "mongo_ok": true, "ready": false, "closed": false,
            "started_at_ms": 1000, "healthy": false
        }));
        let color = |m: &Metrics, at| panel(m, at, 0.0, 10)[0]["accent_color"].as_u64().unwrap();
        assert_eq!(color(&m, 120_999), 0x2ecc71);
        assert_eq!(color(&m, 121_000), 0xe74c3c);
        m.ready = Some(true);
        assert_eq!(color(&m, 121_000), 0x2ecc71);
        m.critical_failed = true;
        assert_eq!(color(&m, 121_000), 0xe74c3c);
    }

    #[test]
    fn duration_rounding_and_voice_summary() {
        assert_eq!(duration(0), "0s");
        assert_eq!(duration(90_061), "1d 1h 1m 1s");
        assert_eq!(duration(86_401), "1d 1s");
        let m = metrics(json!({
            "websocket_ms": 2.5, "started_at_ms": 101, "rss_bytes": 1_310_720,
            "cpu_percent": 2.75, "guild_count": 12, "shard_id": 1, "shard_count": 3,
            "voice_clients": ["connected", "error", "missing", "disconnected"]
        }));
        let view = panel(&m, 100, 3.5, 10);
        let body = view[0]["components"][2]["content"].as_str().unwrap();
        assert!(body.contains("`2 ms` · ⚡ **Resposta** `4 ms`"));
        assert!(body.contains("`0s` · 🧠 **RAM** `1.2 MB`\n🖥️ **CPU** `2.8%`"));
        assert!(body.ends_with("`12` • `2` usando o bot em call • 🧩 **Shard** `2/3`"));
    }

    #[test]
    fn extreme_values_stay_within_one_text_display() {
        let m = Metrics {
            websocket_ms: Some(f64::MAX),
            event_loop_ms: Some(Some(f64::MAX)),
            cpu_percent: Some(f64::MAX),
            rss_bytes: Some(u64::MAX),
            guild_count: u64::MAX,
            shard_id: Some(i64::MAX),
            shard_count: Some(i64::MAX),
            started_at_ms: Some(0),
            ..Default::default()
        };
        let view = panel(&m, u64::MAX, f64::MAX, u64::MAX);
        let body = view[0]["components"][2]["content"].as_str().unwrap();
        assert!(body.contains("9223372036854775808/9223372036854775807"));
        assert!(body.encode_utf16().count() < 4000);
        assert_eq!(measurement(Some(f64::INFINITY)), None);
        assert_eq!(measurement(Some(f64::NAN)), None);
        assert_eq!(measurement(Some(-0.0)).unwrap().to_bits(), 0);
    }

    #[test]
    fn thumbnail_is_bound_to_the_bot_or_a_default_avatar() {
        let url = "https://cdn.discordapp.com/avatars/10/a_0123456789abcdef0123456789abcdef.gif";
        assert!(avatar(url, 10));
        assert!(!avatar(url, 11));
        assert!(avatar("https://cdn.discordapp.com/embed/avatars/5.png", 10));
        for power in 4..=12 {
            assert!(avatar(&format!("{url}?size={}", 1 << power), 10));
        }
        for suffix in [
            "?size=8",
            "?size=0016",
            "?size=96",
            "?size=8192",
            "?size=64&extra=1",
            "#x",
        ] {
            assert!(!avatar(&format!("{url}{suffix}"), 10));
        }
    }
}
