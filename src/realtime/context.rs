//! Explicit, short-lived host data. Publishing cannot trigger an agent turn.
use crate::domain::{text, valid_key};
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use tokio::time::{Duration, Instant};

#[derive(Default)]
pub(super) struct Topics(BTreeMap<String, (Instant, Value)>);
impl Topics {
    fn expire(&mut self) {
        let now = Instant::now();
        self.0.retain(|_, (until, _)| *until > now);
    }
    pub(super) fn publish(&mut self, c: &Value) -> Result<Value> {
        self.expire();
        let topic = text(c, "topic");
        ensure!(valid_key(topic), "invalid topic");
        ensure!(
            self.0.len() < 8 || self.0.contains_key(topic),
            "context slots full"
        );
        let data = &c["data"];
        ensure!(
            !data.is_null() && data.to_string().len() <= 4096,
            "context size exceeded or empty"
        );
        let ttl = c["ttl_ms"].as_u64().unwrap_or(30_000).clamp(100, 300_000);
        self.0.insert(
            topic.to_owned(),
            (Instant::now() + Duration::from_millis(ttl), data.clone()),
        );
        Ok(json!({"type":"context.published","topic":topic,"ttl_ms":ttl}))
    }
    pub(super) fn list(&mut self) -> Value {
        self.expire();
        json!({"type":"context.list","topics":self.0.keys().collect::<Vec<_>>()})
    }
    pub(super) fn clear(&mut self) {
        self.0.clear();
    }
    pub(super) fn pick(&mut self, c: &Value) -> Result<Option<Value>> {
        self.expire();
        let Some(names) = c.get("context_topics") else {
            return Ok(None);
        };
        let names = names
            .as_array()
            .context("context_topics must be an array")?;
        let mut data = json!({});
        for key in names {
            let k = key.as_str().context("bad topic")?;
            let (_, value) = self.0.get(k).context("missing or expired topic")?;
            data[k] = value.clone();
        }
        ensure!(data.to_string().len() <= 4096, "selected context too large");
        Ok(Some(data))
    }
}

#[test]
fn context_is_explicit_scoped_and_expires() {
    let mut topics = Topics::default();
    topics
        .publish(&json!({"topic":"t","data":{"x":1}}))
        .unwrap();
    assert!(
        topics
            .pick(&json!({"context":{"t":"fake"}}))
            .unwrap()
            .is_none()
    );
    let request = json!({"context_topics":["t"]});
    assert_eq!(topics.pick(&request).unwrap().unwrap()["t"]["x"], 1);
    topics.0.get_mut("t").unwrap().0 = Instant::now();
    assert!(topics.pick(&request).is_err());
}
