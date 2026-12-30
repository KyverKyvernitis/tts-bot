//! Resposta de ping no replay. Cada ação descreve uma tentativa no transporte
//! simulado. O despacho já consumiu o evento mesmo se o transporte falhar.
mod render;

use serde::Deserialize;
use serde_json::{json, Value};

const COMPONENTS_V2: u32 = 1 << 15;
const EPHEMERAL: u32 = 1 << 6;

// str.strip() do Python também remove estes quatro separadores nas bordas.
pub(super) fn trim_message(text: &str) -> &str {
    text.trim_matches(|c: char| c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Request {
    /// Tempo entre a entrada e o retorno do envio ou deferimento.
    ack_elapsed_us: u64,
    #[serde(default)]
    metrics: render::Metrics,
    failure: Option<Failure>,
}

// Serde também aceita structs como sequências e variantes como objetos.
// O receptor usa exclusivamente objetos nomeados e falhas em texto.
pub(super) fn parse(input: &Value, request: Value) -> Result<Box<Request>, &'static str> {
    if !input["kind"].is_string()
        || !request.is_object()
        || request.get("metrics").is_some_and(|m| !m.is_object())
        || request.get("failure").is_some_and(|f| !f.is_string())
    {
        return Err("formato inválido de ping");
    }
    serde_json::from_value(request).map_err(|_| "formato inválido de ping")
}

#[derive(Deserialize, PartialEq)]
#[serde(rename_all = "snake_case")]
enum Failure {
    Ack,
    Edit,
    /// Falham tanto a edição da original quanto a tentativa de recuperação.
    Followup,
}

impl Request {
    pub(super) fn actions(
        &self,
        ephemeral: bool,
        bot_id: u64,
        now_ms: u64,
        deadline_ms: u64,
    ) -> Result<Value, &'static str> {
        if !ephemeral && self.failure == Some(Failure::Followup) {
            return Err("unsupported");
        }
        // Compare inteiros antes de converter a duração para exibição. Mesmo
        // no limite de u64 uma confirmação tardia não pode liberar a edição.
        let ack = now_ms
            .checked_add(self.ack_elapsed_us / 1000)
            .filter(|&at| at < deadline_ms && self.failure != Some(Failure::Ack));
        let first = if ephemeral {
            json!({"kind":"defer", "ok":ack.is_some(), "thinking":true, "ephemeral":true})
        } else {
            json!({
                "kind":"send", "ok":ack.is_some(), "flags":COMPONENTS_V2,
                "allowed_mentions":{"parse":[]}, "components":render::loading()
            })
        };
        let Some(at) = ack else {
            return Ok(json!([first]));
        };

        // perf_counter mede em segundos. A conversão intermediária interfere
        // no arredondamento de meias unidades como 0,5015 s.
        let seconds = self.ack_elapsed_us as f64 / 1_000_000.0;
        let panel = render::panel(&self.metrics, at, seconds * 1000.0, bot_id);
        let edited = self.failure.is_none();
        if !ephemeral {
            return Ok(json!([first, {
                "kind":"edit", "ok":edited, "flags":COMPONENTS_V2, "components":panel
            }]));
        }

        // A original herda a visibilidade do defer. Apenas o slash tem
        // recuperação, com o mesmo painel e sem menções nem nova medição.
        let mut actions = vec![
            first,
            json!({
                "kind":"edit_original", "ok":edited, "flags":COMPONENTS_V2,
                "content":null, "embeds":[], "attachments":[], "components":panel
            }),
        ];
        if !edited {
            actions.push(json!({
                "kind":"followup", "ok":self.failure != Some(Failure::Followup),
                "ephemeral":true, "flags":COMPONENTS_V2 | EPHEMERAL,
                "allowed_mentions":{"parse":[]}, "components":panel
            }));
        }
        Ok(Value::Array(actions))
    }
}
