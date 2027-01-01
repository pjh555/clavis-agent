//! Local suggestions are data, never a grant to run a tool.
use crate::{domain::*, runtime::App};
use anyhow::{Result, ensure};
use serde_json::{Value, json};
use std::collections::HashMap;

/// Empirical success with Laplace smoothing. Unknown operations are kept
/// separate as they can still have effects in the application.
pub fn stats(app: &App) -> Result<Vec<Value>> {
    app.db.query(
        "SELECT json_object('tool',tool,'runs',count(*),
        'succeeded',sum(state='succeeded'),'failed',sum(state='failed'),
        'unknown',sum(state='unknown'),
        'score',(1.0+sum(state='succeeded'))/(2+sum(state IN ('succeeded','failed'))))
        FROM ops GROUP BY tool ORDER BY tool",
        [],
    )
}
pub fn recommend(app: &App, body: &Value) -> Result<Value> {
    let available = app.catalog(&Scope::default())?;
    let ctx = if body["context"].is_object() {
        &body["context"]
    } else {
        body
    };
    if ctx["sensitivity"] == "secret" || app.config["actions"]["enabled"] == false {
        return Ok(json!({"ok":true,"disabled":true,"proposals":[],"actions":[]}));
    }
    let mut ranking: HashMap<String, f64> = stats(app)?
        .into_iter()
        .map(|x| {
            (
                text(&x, "tool").to_owned(),
                x["score"].as_f64().unwrap_or(0.5),
            )
        })
        .collect();
    for f in app.db.query(
        "SELECT body FROM events WHERE kind='feedback' ORDER BY seq DESC LIMIT 100",
        [],
    )? {
        let name = text(&f["data"], "recommendation_id");
        let change = match text(&f["data"], "action") {
            "dismiss" | "reject" | "dislike" => -0.1,
            "accept" | "like" | "execute" => 0.1,
            _ => continue,
        };
        *ranking.entry(name.to_owned()).or_insert(0.5) += change;
    }
    let choices = match text(ctx, "type") {
        "file" | "files" => vec![
            ("read_file", "提取正文"),
            ("ocr_image", "识别图片文字"),
            ("search_files", "查找文件"),
        ],
        _ if !text(ctx, "text").is_empty() => vec![
            ("recall_memory", "查找相关记忆"),
            ("remember", "保存笔记"),
            ("create_document", "整理为文档"),
        ],
        _ => vec![
            ("list_files", "列出工作区文件"),
            ("search_files", "查找文件"),
            ("recall_memory", "查找记忆"),
        ],
    };
    let mut actions = vec![];
    for (name, label) in choices {
        if available.iter().any(|x| x["name"] == name) {
            let score = ranking.get(name).copied().unwrap_or(0.5).clamp(0.0, 1.0);
            actions.push(json!({"recommendation_id":name,"tool":name,"label":label,"score":score}));
        }
    }
    actions.sort_by(|a, b| {
        b["score"]
            .as_f64()
            .unwrap()
            .total_cmp(&a["score"].as_f64().unwrap())
    });
    Ok(json!({"ok":true,"proposals":actions,"actions":actions}))
}
pub fn annotate(rt: &App, b: &Value) -> Result<Value> {
    let list = b["annotations"]
        .as_array()
        .ok_or_else(|| anyhow::anyhow!("missing annotations"))?;
    ensure!(list.len() <= 128, "too many annotations");
    for item in list {
        ensure!(
            !text(item, "text").is_empty() && text(item, "text").len() <= 2048,
            "annotation text required"
        );
    }
    rt.db.put("document", "annotations", &json!(list))?;
    Ok(json!({"ok":true,"annotations":list}))
}
