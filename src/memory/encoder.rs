//! Optional embedding providers. Local features encode spelling only. A remote
//! service must return exactly one finite, nonzero float vector per input.
use super::*;
use anyhow::anyhow;
use reqwest::{Client, Url};
use std::sync::Arc;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Settings {
    #[serde(default)]
    pub enabled: bool,
    #[serde(default)]
    pub auto_recall: bool,
    #[serde(default)]
    pub endpoint: Option<String>,
    #[serde(default)]
    pub model: Option<String>,
    #[serde(default)]
    pub api_key_env: Option<String>,
    #[serde(default)]
    pub threshold: Option<f32>,
}

pub(crate) struct Encoder {
    remote: Option<(Client, Url, String)>,
    pub(super) space: String,
    pub(super) auto: bool,
    pub(super) threshold: f32,
}

impl Encoder {
    pub(crate) fn load(cfg: &Value) -> Result<Option<Arc<Self>>> {
        let c = Config::read(cfg)?;
        let Some(settings) = c.vector.filter(|v| c.enabled && v.enabled) else {
            return Ok(None);
        };
        ensure!(
            !settings.auto_recall || c.auto_recall,
            "vector auto_recall requires memory.auto_recall"
        );
        let (remote, space, default) = match (settings.endpoint, settings.model) {
            (None, None) if settings.api_key_env.is_none() => (None, "local-ngram-v1".into(), 0.15),
            (Some(url), Some(model)) if valid_key(&model) && model.trim() == model => {
                let url = crate::endpoint::parse_url(&url)?;
                let client = crate::endpoint::client(settings.api_key_env.as_deref(), 15)?;
                let space = json!([url.as_str(), model]).to_string();
                (Some((client, url, model)), space, 0.5)
            }
            _ => bail!("configure both vector.endpoint and vector.model or neither"),
        };
        let threshold = settings.threshold.unwrap_or(default);
        ensure!((0.0..=1.0).contains(&threshold), "invalid vector threshold");
        Ok(Some(Arc::new(Self {
            remote,
            space,
            auto: settings.auto_recall,
            threshold,
        })))
    }

    pub(super) async fn encode(&self, input: &[String]) -> Result<Vec<Vec<f32>>> {
        let Some((client, url, model)) = &self.remote else {
            return input.iter().map(|s| local(s)).collect();
        };
        let mut response = client
            .post(url.clone())
            .json(&json!({"input":input,"model":model,"encoding_format":"float"}))
            .send()
            .await
            .map_err(|_| anyhow!("embedding service unavailable"))?;
        ensure!(
            response.status().is_success(),
            "embedding HTTP {}",
            response.status().as_u16()
        );
        let mut body = vec![];
        while let Some(chunk) = response
            .chunk()
            .await
            .map_err(|_| anyhow!("embedding service disconnected"))?
        {
            ensure!(
                body.len() + chunk.len() <= 4 * 1024 * 1024,
                "embedding response too large"
            );
            body.extend_from_slice(&chunk);
        }
        decode(&body, input.len())
    }
}

fn decode(body: &[u8], count: usize) -> Result<Vec<Vec<f32>>> {
    #[derive(Deserialize)]
    struct Item {
        index: usize,
        embedding: Vec<f32>,
    }
    #[derive(Deserialize)]
    struct Response {
        data: Vec<Item>,
    }
    let mut data = serde_json::from_slice::<Response>(body)
        .map_err(|_| anyhow!("malformed embedding response"))?
        .data;
    ensure!(
        data.len() == count && count != 0,
        "incorrect embedding count"
    );
    data.sort_unstable_by_key(|v| v.index);
    let dim = data[0].embedding.len();
    data.into_iter()
        .enumerate()
        .map(|(i, row)| {
            ensure!(
                row.index == i && row.embedding.len() == dim,
                "invalid embedding index or dimension"
            );
            normalize(row.embedding)
        })
        .collect()
}

fn normalize(mut vector: Vec<f32>) -> Result<Vec<f32>> {
    ensure!(
        (1..=4096).contains(&vector.len()),
        "unsupported embedding dimension"
    );
    let norm = vector
        .iter()
        .map(|x| f64::from(*x).powi(2))
        .sum::<f64>()
        .sqrt();
    ensure!(norm.is_finite() && norm > 0., "invalid embedding norm");
    for x in &mut vector {
        *x = (f64::from(*x) / norm) as f32;
    }
    Ok(vector)
}

// Stable signed feature hashing of Unicode character pairs and triples.
// Boundary markers let short runs (e.g. C or Go) participate in the ranking.
fn local(s: &str) -> Result<Vec<f32>> {
    let mut bins = vec![0.; 1024];
    for word in s
        .to_lowercase()
        .split(|c: char| !c.is_alphanumeric())
        .filter(|s| !s.is_empty())
    {
        let mut a = 0u32;
        let mut b = 0u32;
        for c in word.chars().map(u32::from).chain([0]) {
            let pair = b.wrapping_mul(0x9e3779b1).wrapping_add(c);
            for x in [pair, pair ^ a.wrapping_mul(0x85ebca77)] {
                let h = (x ^ (x >> 16)).wrapping_mul(0x7feb352d);
                bins[(h >> 22) as usize] += if h & 0x10000 == 0 { 1. } else { -1. };
            }
            a = b;
            b = c;
        }
    }
    if bins.iter().all(|x| *x == 0.) {
        bins[0] = 1.;
    }
    normalize(bins)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn response_must_be_a_complete_bijection() {
        let bytes = |data: Value| json!({"data":data}).to_string().into_bytes();
        let item = |i: usize, embedding: Value| json!({"index":i,"embedding":embedding});
        let a = item(0, json!([3, 4]));
        let b = item(1, json!([0, -2]));
        assert_eq!(
            decode(&bytes(json!([b, a])), 2).unwrap(),
            vec![vec![0.6, 0.8], vec![0., -1.]]
        );
        for invalid in [
            json!([a]),
            json!([a, a]),
            json!([a, b, b]),
            json!([a, item(2, json!([0, 1]))]),
            json!([a, item(1, json!([0, 0]))]),
            json!([a, item(1, json!([1]))]),
        ] {
            assert!(decode(&bytes(invalid), 2).is_err());
        }
        assert!(normalize(vec![f32::NAN]).is_err());
        assert!(normalize(vec![0.1; 4097]).is_err());
    }
}
