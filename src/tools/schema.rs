//! Deliberately bounded subset of JSON Schema. Unsupported keywords are
//! rejected at registration instead of being misrepresented to the model.
use anyhow::{Context, Result, bail, ensure};
use serde_json::{Value, json};
use std::collections::HashSet;

/// Normalize closed objects in the same schema used for both discovery
/// and execution. Dynamic MCP tools are the sole explicit open-object case.
pub(super) fn check(rule: &mut Value, open: bool) -> Result<()> {
    ensure!(
        rule["type"] == "object",
        "tool parameters must be an object"
    );
    ensure!(serde_json::to_vec(rule)?.len() <= 32768, "schema too large");
    check_node(rule, 0, open)
}
fn check_node(rule: &mut Value, depth: usize, open: bool) -> Result<()> {
    ensure!(depth <= 16, "schema too deep");
    let kind = rule["type"].as_str().context("schema type missing")?;
    let fields: &[&str] = match kind {
        "object" => &["properties", "required", "additionalProperties"],
        "array" => &["items", "minItems", "maxItems"],
        "string" => &["minLength", "maxLength"],
        "integer" | "number" => &["minimum", "maximum"],
        "boolean" | "null" => &[],
        _ => bail!("unsupported schema type"),
    };
    for key in rule.as_object().context("invalid schema")?.keys() {
        ensure!(
            matches!(key.as_str(), "type" | "description" | "enum")
                || fields.contains(&key.as_str()),
            "unsupported schema keyword: {key}"
        );
    }
    if let Some(d) = rule.get("description") {
        ensure!(d.is_string(), "invalid description");
    }
    match kind {
        "object" => {
            let obj = rule.as_object_mut().unwrap();
            let extra = obj.entry("additionalProperties").or_insert(json!(false));
            ensure!(
                *extra == false || (open && *extra == true),
                "expected closed object schema"
            );
            let props = obj
                .entry("properties")
                .or_insert_with(|| json!({}))
                .as_object_mut()
                .context("invalid properties")?;
            ensure!(props.len() <= 128, "too many properties");
            for (name, subrule) in props {
                ensure!(
                    !name.is_empty() && name.len() <= 128 && !name.chars().any(char::is_control),
                    "invalid property name"
                );
                check_node(subrule, depth + 1, false)?;
            }
            if let Some(required) = rule.get("required") {
                let mut seen = HashSet::new();
                for key in required.as_array().context("required must be an array")? {
                    let name = key.as_str().context("invalid required property")?;
                    ensure!(
                        rule["properties"].get(name).is_some() && seen.insert(name),
                        "missing or duplicate required property"
                    );
                }
            }
        }
        "array" => {
            size_bounds(rule, "minItems", "maxItems")?;
            check_node(
                rule.get_mut("items").context("missing array item schema")?,
                depth + 1,
                false,
            )?;
        }
        "string" => {
            size_bounds(rule, "minLength", "maxLength")?;
        }
        "integer" => {
            numeric_bounds(rule, integer)?;
        }
        "number" => {
            numeric_bounds(rule, Value::as_f64)?;
        }
        _ => (),
    }
    if let Some(items) = rule.get("enum") {
        let items = items.as_array().context("invalid enum")?;
        ensure!((1..=256).contains(&items.len()), "invalid enum length");
        for (i, value) in items.iter().enumerate() {
            ensure!(!items[..i].contains(value), "duplicate enum value");
            validate(rule, value)?;
        }
    }
    Ok(())
}

fn integer(v: &Value) -> Option<i128> {
    v.as_i64()
        .map(i128::from)
        .or_else(|| v.as_u64().map(i128::from))
}

fn numeric_bounds<T: PartialOrd>(
    rule: &Value,
    parse: fn(&Value) -> Option<T>,
) -> Result<(Option<T>, Option<T>)> {
    let bound = |key| {
        rule.get(key)
            .map(|v| parse(v).context("invalid numeric bound"))
            .transpose()
    };
    let lo = bound("minimum")?;
    let hi = bound("maximum")?;
    if let (Some(a), Some(b)) = (&lo, &hi) {
        ensure!(a <= b, "inverted numeric range");
    }
    Ok((lo, hi))
}

fn size_bounds(rule: &Value, min: &str, max: &str) -> Result<std::ops::RangeInclusive<u64>> {
    let size = |key: &str| {
        rule.get(key)
            .map(|v| v.as_u64().context("invalid size bound"))
            .transpose()
    };
    let min = size(min)?.unwrap_or(0);
    let max = size(max)?.unwrap_or(u64::MAX);
    ensure!(min <= max, "inverted size range");
    Ok(min..=max)
}

fn number<T: PartialOrd>(rule: &Value, v: &Value, parse: fn(&Value) -> Option<T>) -> Result<()> {
    let value = parse(v).context("expected numeric value of declared type")?;
    let (lo, hi) = numeric_bounds(rule, parse)?;
    ensure!(
        lo.is_none_or(|lower| value >= lower) && hi.is_none_or(|upper| value <= upper),
        "value out of bounds"
    );
    Ok(())
}

/// Only use after check(). Errors identify declared arguments, never values.
pub(super) fn validate(rule: &Value, v: &Value) -> Result<()> {
    if let Some(values) = rule["enum"].as_array() {
        ensure!(values.contains(v), "argument not in enum");
    }
    match rule["type"].as_str() {
        Some("object") => {
            let obj = v.as_object().context("expected object")?;
            for name in rule["required"].as_array().into_iter().flatten() {
                let key = name.as_str().context("invalid required field")?;
                ensure!(obj.contains_key(key), "missing argument {key}");
            }
            for (key, val) in obj {
                if let Some(subrule) = rule["properties"].get(key) {
                    validate(subrule, val).with_context(|| format!("invalid argument {key}"))?;
                } else {
                    ensure!(rule["additionalProperties"] == true, "unknown argument");
                }
            }
        }
        Some("array") => {
            let arr = v.as_array().context("expected array")?;
            ensure!(
                size_bounds(rule, "minItems", "maxItems")?.contains(&(arr.len() as u64)),
                "invalid array length"
            );
            for item in arr {
                validate(&rule["items"], item)?;
            }
        }
        Some("string") => {
            let s = v.as_str().context("expected string")?;
            ensure!(
                !s.contains('\0')
                    && size_bounds(rule, "minLength", "maxLength")?
                        .contains(&(s.chars().count() as u64)),
                "invalid string"
            );
        }
        Some("integer") => number(rule, v, integer)?,
        Some("number") => number(rule, v, Value::as_f64)?,
        Some("null") => ensure!(v.is_null(), "expected null"),
        Some("boolean") => ensure!(v.is_boolean(), "expected boolean"),
        _ => bail!("unsupported schema"),
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn object_and_array_constraints_are_recursive() {
        let mut schema = json!({"type":"object","required":["x"],"properties":{"x":{"type":"array","minItems":1,"maxItems":2,"items":{"type":"object","required":["kind"],"properties":{"kind":{"type":"string","enum":["a","b"]}}}}}});
        check(&mut schema, false).unwrap();
        validate(&schema, &json!({"x":[{"kind":"a"}]})).unwrap();
        for v in [
            json!({}),
            json!({"x":[]}),
            json!({"x":[{"kind":"c"}]}),
            json!({"x":[{"kind":"a","extra":1}]}),
            json!({"x":[{"kind":null}]}),
        ] {
            assert!(validate(&schema, &v).is_err());
        }
    }
    #[test]
    fn integer_bounds_are_exact_above_f64_precision() {
        let mut rule = json!({"type":"integer","minimum":0,"maximum":9007199254740992_u64});
        check_node(&mut rule, 0, false).unwrap();
        validate(&rule, &json!(9007199254740992_u64)).unwrap();
        for invalid in [json!(-1), json!(1.5), json!(9007199254740993_u64)] {
            assert!(validate(&rule, &invalid).is_err());
        }
    }
    #[test]
    fn unsupported_or_ambiguous_definitions_are_rejected() {
        for mut r in [
            json!({"type":"object","required":["typo"]}),
            json!({"type":"object","additionalProperties":true}),
            json!({"type":"object","properties":{"x":{"type":"number","maximum":2,"minimum":3}}}),
            json!({"type":"object","properties":{"x":{"type":"array"}}}),
            json!({"type":"object","properties":{"x":{"type":"string","pattern":"abc"}}}),
            json!({"type":"object","properties":{"x":{"type":"boolean","enum":[1]}}}),
        ] {
            assert!(check(&mut r, false).is_err());
        }
    }
}
