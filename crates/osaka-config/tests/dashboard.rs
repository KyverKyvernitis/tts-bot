//! The same ordered cases run through the dashboard's TypeScript planner.
use osaka_config::{plan_tts_enabled, Decision, Entry, RawValue};
use serde_json::Value;

fn raw(value: &Value) -> RawValue<'_> {
    match value {
        Value::Null => RawValue::Null,
        Value::Bool(v) => RawValue::Bool(*v),
        Value::Number(n) => RawValue::Number(n.as_f64().unwrap()),
        Value::String(s) => RawValue::Text(s),
        Value::Array(_) => RawValue::Array,
        Value::Object(_) => RawValue::Object,
    }
}

#[test]
fn compare_dashboard_cases() {
    let cases: Vec<Value> = serde_json::from_str(include_str!("fixtures/dashboard.json")).unwrap();
    assert!(!cases.is_empty());
    for case in &cases {
        let id = case["id"].as_str().unwrap();
        let current = case["current"].as_bool().unwrap();
        let count = case["prefix_unknown"].as_u64().unwrap_or(0) as usize;
        let mut entries = vec![Entry::NotInCatalog; count];
        for pair in case["entries"].as_array().unwrap() {
            entries.push(Entry::Field(pair[0].as_str().unwrap(), raw(&pair[1])));
        }
        let decision = plan_tts_enabled(current, &entries);
        if case["delegate"] == true {
            assert_eq!(decision, Decision::Delegate, "{id}");
            continue;
        }
        let Decision::Compare(plan) = decision else {
            panic!("unexpected delegation for {id}");
        };
        let saved = case["unchanged"] != true;
        let expected = if saved {
            case["value"].as_bool().unwrap()
        } else {
            current
        };
        let fields: &[&str] = if saved { &["tts.enabled"] } else { &[] };
        let sections: &[&str] = if saved { &["tts"] } else { &[] };
        assert_eq!(plan.saved, fields, "{id}");
        assert_eq!(plan.changed_sections, sections, "{id}");
        assert_eq!(plan.requests_revision(), saved, "{id}");
        assert_eq!(plan.tts_enabled, expected, "{id}");
        assert_eq!(plan.mark_disabled, current && !expected, "{id}");
    }
}
