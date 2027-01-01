//! Project only a small set of schemas when a session has many tools.
//! Discovery is advisory. The real policy is rechecked at dispatch.
use crate::{
    Runtime,
    domain::{Work, short, text},
};
use anyhow::{Result, ensure};
use serde_json::{Value, json};

const FIRST_PAGE: usize = 32;
const RECENT: usize = 12;
pub(super) fn spec() -> Value {
    json!({"name":"search_tools","description":"Find additional tools by name or words in their descriptions. The next turn of this model call loop will include schemas of the matches. Try another query before assuming an action is unavailable.","permission":"catalog","risk":"read",
        "parameters":{"type":"object","properties":{"query":{"type":"string","minLength":1,"maxLength":180},
            "offset":{"type":"integer","minimum":0,"maximum":512}},"required":["query"]}})
}
impl Runtime {
    pub(crate) fn model_catalog(&self, w: &Work) -> Result<Vec<Value>> {
        let mut catalog = self.catalog(&self.scope(w)?)?;
        if catalog.len() <= FIRST_PAGE || !catalog.iter().any(|t| t["name"] == "search_tools") {
            return Ok(catalog);
        }
        // Recompute the visible set on every model call, including resumes.
        catalog.sort_by_key(|tool| {
            let name = text(tool, "name");
            if name == "search_tools" {
                return 0;
            }
            if let Some(rank) = w.discovered.iter().rev().position(|x| x == name) {
                return 1 + rank;
            }
            if matches!(text(tool, "permission"), "native" | "mcp") {
                return RECENT + 2;
            }
            RECENT + 1
        });
        catalog.truncate(FIRST_PAGE);
        Ok(catalog)
    }
    pub(crate) fn search_tools(&self, w: &Work, args: &Value) -> Result<Value> {
        let query = text(args, "query").to_lowercase();
        ensure!(!query.is_empty(), "nonempty tool search required");
        let offset = args["offset"].as_u64().unwrap_or(0) as usize;
        let mut hits: Vec<_> = self
            .catalog(&self.scope(w)?)?
            .into_iter()
            .filter_map(|t| {
                let name = text(&t, "name");
                if name == "search_tools" {
                    return None;
                }
                let label = name.to_lowercase();
                let description = text(&t, "description");
                let lower = description.to_lowercase();
                let score = if label == query {
                    0
                } else if label.contains(&query) {
                    1
                } else if query
                    .split_whitespace()
                    .all(|q| label.contains(q) || lower.contains(q))
                {
                    2
                } else {
                    return None;
                };
                Some((
                    score,
                    json!({"name":name,"description":short(description,200),"risk":t["risk"]}),
                ))
            })
            .collect();
        hits.sort_by_key(|(rank, _)| *rank);
        let count = hits.len();
        let results: Vec<_> = hits
            .into_iter()
            .skip(offset)
            .take(8)
            .map(|(_, m)| m)
            .collect();
        let next = (offset + results.len() < count).then_some(offset + results.len());
        Ok(json!({"matches":results,"total":count,"next_offset":next}))
    }
}
impl Work {
    pub(crate) fn include_matches(&mut self, results: &Value) {
        for item in results["matches"].as_array().into_iter().flatten().rev() {
            let name = text(item, "name");
            self.discovered.retain(|n| n != name);
            self.discovered.push(name.to_owned());
            if self.discovered.len() > RECENT {
                self.discovered.remove(0);
            }
        }
    }
}
