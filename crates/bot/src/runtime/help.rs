//! Rota de ajuda local. A cog só devolve o cartão. O núcleo mantém
//! destinatário, privacidade, prazo e a lista de operações permitidas.
use super::{feedback, Check};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::{
    os::unix::net::UnixStream,
    time::{Duration, Instant},
};

const PROBE: &str = "18446744073709551613";
const INVALID: &str = "invalid_help_reply";

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Help {
    v: u8,
    op: String,
    event_id: String,
    actor_id: String,
    guild_id: String,
    channel_id: String,
    source: String,
    subject: Option<String>,
    bot_prefix: String,
    remaining_ms: u64,
}

fn fields(value: &Value, allowed: &[&str]) -> bool {
    value
        .as_object()
        .is_some_and(|obj| obj.keys().all(|k| allowed.contains(&k.as_str())))
}

fn id(s: &str) -> bool {
    !s.starts_with('0') && s.bytes().all(|b| b.is_ascii_digit()) && s.parse::<u64>().is_ok()
}

impl Help {
    pub fn parse(value: Value) -> Check<Self> {
        let request: Self = serde_json::from_value(value).map_err(|_| "invalid_help")?;
        if request.v != 1
            || request.op != "help.open"
            || request.event_id == PROBE
            || ![
                &request.event_id,
                &request.actor_id,
                &request.guild_id,
                &request.channel_id,
            ]
            .iter()
            .all(|s| id(s))
            || !matches!(request.source.as_str(), "prefix" | "slash")
            || request.bot_prefix.is_empty()
            || request.bot_prefix.len() > 256
            || request
                .subject
                .as_ref()
                .is_some_and(|s| s.chars().count() > 4000)
            || !(1..=3000).contains(&request.remaining_ms)
        {
            return Err("invalid_help");
        }
        Ok(request)
    }

    pub fn deadline(&self, start: Instant) -> Instant {
        start + Duration::from_millis(self.remaining_ms)
    }

    pub fn probe(stream: UnixStream, deadline: Instant) -> Check<()> {
        let request = Self {
            v: 1,
            op: "help.open".into(),
            event_id: PROBE.into(),
            guild_id: "1".into(),
            actor_id: "12".into(),
            channel_id: "11".into(),
            bot_prefix: "_".into(),
            source: "slash".into(),
            subject: None,
            remaining_ms: 1500,
        };
        request.call(stream, deadline).map(|_| ())
    }

    pub fn call(mut self, stream: UnixStream, deadline: Instant) -> Check<Value> {
        self.remaining_ms = self
            .remaining_ms
            .min(feedback::remaining(deadline)?.as_millis() as u64);
        let bytes = feedback::exchange(stream, &self, deadline)?;
        let data = crate::record::decode(&bytes).map_err(|_| INVALID)?;
        let result = self.validate(data)?;
        feedback::remaining(deadline)?;
        Ok(result)
    }

    fn validate(&self, value: Value) -> Check<Value> {
        validate_help(value, &self.event_id, &self.actor_id, &self.source)
    }
}

pub fn validate_help(value: Value, event: &str, actor: &str, source: &str) -> Check<Value> {
    if !matches!(source, "prefix" | "slash")
        || !id(actor)
        || !id(event)
        || value["v"] != 1
        || value["event_id"] != event
    {
        return Err(INVALID);
    }
    if value["status"] == "error"
        && fields(&value, &["v", "event_id", "status", "code"])
        && value["code"].is_string()
    {
        return Err("worker_rejected");
    }
    if !fields(
        &value,
        &[
            "v",
            "event_id",
            "actor_id",
            "status",
            "action",
            "source",
            "ephemeral",
            "components",
        ],
    ) || value["status"] != "ok"
        || value["action"] != "help_card"
        || value["actor_id"] != actor
        || value["source"] != source
        || value["ephemeral"] != (source == "slash")
    {
        return Err(INVALID);
    }
    let rows = value["components"].as_array().ok_or(INVALID)?;
    if !(2..=3).contains(&rows.len()) || !card(&rows[0]) {
        return Err(INVALID);
    }
    let base = format!("help:v1:{}:{}:", source, actor);
    if !["0", "1"]
        .iter()
        .any(|flag| controls(&rows[1..], &format!("{base}{flag}:")))
    {
        return Err(INVALID);
    }
    Ok(value)
}
fn card(row: &Value) -> bool {
    if row["type"] != 17
        || !fields(row, &["type", "accent_color", "spoiler", "components"])
        || !(row["accent_color"].is_null()
            || row["accent_color"].as_u64().is_some_and(|v| v <= 0xff_ffff))
        || row.get("spoiler").is_some_and(|v| !v.is_boolean())
    {
        return false;
    }
    let Some(entries) = row["components"].as_array() else {
        return false;
    };
    let mut total = 0;
    for entry in entries {
        match entry["type"].as_u64() {
            Some(10) if fields(entry, &["type", "content"]) => {
                let Some(s) = entry["content"].as_str() else {
                    return false;
                };
                total += s.chars().count();
            }
            Some(14)
                if fields(entry, &["type", "divider", "spacing"])
                    && entry["divider"].is_boolean()
                    && matches!(entry["spacing"].as_u64(), Some(1 | 2)) => {}
            Some(9) if fields(entry, &["type", "components", "accessory"]) => {
                let thumb = &entry["accessory"];
                if thumb["type"] != 11
                    || !fields(thumb, &["type", "media", "description", "spoiler"])
                    || thumb.get("spoiler").is_some_and(|v| !v.is_boolean())
                    || thumb.get("description").is_some_and(|v| !text(v, 1024))
                    || !fields(&thumb["media"], &["url"])
                    || !thumb["media"]["url"].as_str().is_some_and(|url| {
                        url.starts_with("https://cdn.discordapp.com/avatars/")
                            || url.starts_with("https://cdn.discordapp.com/embed/avatars/")
                    })
                {
                    return false;
                }
                let Some([text]) = entry["components"].as_array().map(Vec::as_slice) else {
                    return false;
                };
                if text["type"] != 10 || !fields(text, &["type", "content"]) {
                    return false;
                }
                let Some(s) = text["content"].as_str() else {
                    return false;
                };
                total += s.chars().count();
            }
            _ => return false,
        }
    }
    (1..=4000).contains(&total) && entries.len() <= 30
}

fn text(v: &Value, max: usize) -> bool {
    v.as_str()
        .is_some_and(|s| !s.is_empty() && s.chars().count() <= max)
}

fn emoji(v: &Value) -> bool {
    fields(v, &["id", "name", "animated"])
        && text(&v["name"], 64)
        && (v["id"].is_null()
            || v["id"].as_str().is_some_and(id)
            || v["id"].as_u64().is_some_and(|n| n != 0))
        && v.get("animated").is_none_or(Value::is_boolean)
}

fn controls(rows: &[Value], prefix: &str) -> bool {
    let mut seen = std::collections::BTreeSet::new();
    for row in rows {
        if row["type"] != 1 || !fields(row, &["type", "components"]) {
            return false;
        }
        let Some(items) = row["components"].as_array() else {
            return false;
        };
        if items.is_empty() || items.len() > 3 {
            return false;
        }
        for item in items {
            if item.get("disabled").is_some_and(|v| !v.is_boolean())
                || item.get("label").is_some_and(|v| !text(v, 80))
                || item.get("emoji").is_some_and(|v| !emoji(v))
            {
                return false;
            }
            let action = item["custom_id"]
                .as_str()
                .and_then(|s| s.strip_prefix(prefix));
            let kind = match (item["type"].as_u64(), action) {
                (Some(2), None)
                    if item.get("custom_id").is_none()
                        && item["style"] == 5
                        && item["label"] == "Dashboard"
                        && item["url"] == "https://osaka.is-a.bot/"
                        && fields(item, &["type", "label", "url", "style", "disabled"]) =>
                {
                    "dashboard"
                }
                (Some(2), Some(name @ ("home" | "close")))
                    if fields(
                        item,
                        &["type", "style", "custom_id", "disabled", "emoji", "label"],
                    ) && ((name == "close" && item["style"] == 4 && emoji(&item["emoji"]))
                        || (name == "home" && item["style"] == 2 && item["label"] == "Início")) =>
                {
                    name
                }
                (Some(3), Some("area"))
                    if items.len() == 1
                        && item["min_values"] == 1
                        && item["max_values"] == 1
                        && item.get("required").is_none_or(Value::is_boolean)
                        && text(&item["placeholder"], 150)
                        && fields(
                            item,
                            &[
                                "type",
                                "custom_id",
                                "options",
                                "placeholder",
                                "required",
                                "disabled",
                                "min_values",
                                "max_values",
                            ],
                        ) =>
                {
                    let Some(opts) = item["options"].as_array() else {
                        return false;
                    };
                    if !(1..=25).contains(&opts.len())
                        || !opts.iter().all(|o| {
                            fields(o, &["label", "description", "value", "default", "emoji"])
                                && text(&o["label"], 100)
                                && o.get("description").is_none_or(|v| text(v, 100))
                                && o.get("default").is_none_or(Value::is_boolean)
                                && o.get("emoji").is_none_or(emoji)
                                && o["value"]
                                    .as_str()
                                    .is_some_and(|v| v.starts_with("category:") && v.len() <= 100)
                        })
                    {
                        return false;
                    }
                    "area"
                }
                _ => return false,
            };
            if !seen.insert(kind) {
                return false;
            }
        }
    }
    seen.contains("close") && seen.contains("dashboard")
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn reject_wrong_actor_privacy_destination_and_link() {
        let request=Help::parse(json!({"v":1,"op":"help.open","event_id":"1","actor_id":"12","guild_id":"2","channel_id":"3",
            "source":"slash","bot_prefix":"_","remaining_ms":500})).unwrap();
        let reply = json!({"v":1,"event_id":"1","actor_id":"12","source":"slash","ephemeral":true,"status":"ok","action":"help_card",
          "components":[{"type":17,"components":[{"type":10,"content":"Ajuda"}]},
          {"type":1,"components":[{"type":2,"style":4,"custom_id":"help:v1:slash:12:0:close","emoji":{"name":"✖️","id":null}},
              {"type":2,"style":5,"label":"Dashboard","url":"https://osaka.is-a.bot/"}]}]});
        assert!(request.validate(reply.clone()).is_ok());
        for (path, value) in [
            ("/event_id", json!("2")),
            ("/actor_id", json!("13")),
            ("/ephemeral", json!(false)),
            ("/source", json!("prefix")),
            ("/action", json!("resolve_confirmation")),
            (
                "/components/1/components/0/emoji",
                json!({"name":"x","url":"https://example.org/"}),
            ),
            ("/components/1/components/0/style", json!(5)),
            (
                "/components/1/components/0/custom_id",
                json!("help:v1:slash:13:0:close"),
            ),
            (
                "/components/1/components/1/url",
                json!("https://example.org/"),
            ),
        ] {
            let mut bad = reply.clone();
            *bad.pointer_mut(path).unwrap() = value;
            assert_eq!(request.validate(bad), Err(INVALID));
        }
        let mut bad = reply;
        bad["channel_id"] = json!("3");
        assert_eq!(request.validate(bad), Err(INVALID));
        assert!(crate::record::decode(br#"{"x":[{"type":1,"type":2}]}"#).is_err());
    }
}
