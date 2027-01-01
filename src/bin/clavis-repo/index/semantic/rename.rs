//! Translate only simple identifier renames into reviewable literal edits.
//! No LSP command, filesystem operation or model-supplied replacement is run.
use super::{Action, Index, Job, Path, Query, Repo, Session, line};
use anyhow::{Context, Result, ensure};
use clavis_agent::Harness;
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::BTreeMap;

#[derive(Deserialize)]
struct Site {
    path: String,
    line: usize,
    column: usize,
    end_line: usize,
    end_column: usize,
    text: String,
    new_text: String,
}

#[derive(PartialEq, Eq)]
struct Position(String, usize, usize);

struct Proposal {
    edits: Vec<Value>,
    old_name: String,
    new_name: String,
    before: Vec<Position>,
    after: Vec<Position>,
}

// Extend repeated lines until the patcher's exact, unique match rule holds.
// Merge overlapping windows before emitting any edit, including repeated calls
// on one line. Bound growth independently of the 2 MiB input file limit.
fn hunks(path: &str, text: &str, sites: &[Site]) -> Result<Vec<Value>> {
    let mut starts = vec![0];
    starts.extend(text.match_indices('\n').map(|(i, _)| i + 1));
    starts.push(text.len());
    let mut windows: Vec<(usize, usize)> = Vec::new();
    let mut spans = Vec::new();
    for site in sites {
        let row = site.line - 1;
        let begin = starts[row];
        let end = starts[row + 1];
        let offset = text[begin..end]
            .char_indices()
            .nth(site.column - 1)
            .context("rename starts beyond source")?
            .0
            + begin;
        let stop = offset + site.text.len();
        ensure!(
            text.get(offset..stop) == Some(site.text.as_str()),
            "rename source mismatch"
        );
        ensure!(
            spans.last().is_none_or(|&(_, last, _)| last <= offset),
            "overlapping rename sites"
        );
        spans.push((offset, stop, &site.new_text));

        let mut radius = 0;
        let (start, end) = loop {
            let start = starts[row.saturating_sub(radius)];
            let end = starts[(row + 1 + radius).min(starts.len() - 1)];
            ensure!(end - start <= 12000, "rename context too large");
            let needle = &text[start..end];
            if text.find(needle) == text.rfind(needle) {
                break (start, end);
            }
            ensure!(radius < 32, "ambiguous rename context");
            radius = (radius * 2).max(1);
        };
        let mut start = start;
        let mut end = end;
        while windows.last().is_some_and(|&(_, b)| b >= start) {
            let (a, b) = windows.pop().unwrap();
            start = start.min(a);
            end = end.max(b);
        }
        windows.push((start, end));
    }
    let mut edits = Vec::new();
    let mut spans = spans.into_iter().peekable();
    for (start, end) in windows {
        ensure!(end - start <= 12000, "rename context too large");
        let mut replacement = String::new();
        let mut last = start;
        while let Some((a, b, name)) = spans.next_if(|&(a, _, _)| a < end) {
            replacement.push_str(&text[last..a]);
            replacement.push_str(name);
            last = b;
        }
        replacement.push_str(&text[last..end]);
        edits.push(json!({"path":path,"old_text":&text[start..end],"new_text":replacement}));
    }
    Ok(edits)
}

fn proposal(idx: &Index, q: &Query, items: &[Value]) -> Result<Proposal> {
    let new = q.new_name.as_deref().context("missing new name")?;
    let mut groups = BTreeMap::<String, Vec<Site>>::new();
    let mut selected = false;
    let mut old = None;
    for item in items {
        let site: Site = serde_json::from_value(item.clone())?;
        ensure!(
            idx.editable.contains(&site.path),
            "rename touches non-editable file"
        );
        let src = &idx
            .sources
            .get(&site.path)
            .context("missing rename source")?
            .text;
        ensure!(
            site.line > 0
                && site.column > 0
                && site.line == site.end_line
                && site.end_column.checked_sub(site.column) == Some(site.text.chars().count())
                && site.new_text == new
                && site.text != new
                && super::identifier(&site.text),
            "expected plain identifier substitutions"
        );
        line(src, site.line - 1)?;
        ensure!(
            old.get_or_insert_with(|| site.text.clone()) == &site.text,
            "rename includes different identifiers"
        );
        selected |= site.path == q.path
            && site.line == q.line
            && (site.column..site.end_column).contains(&q.column);
        groups.entry(site.path.clone()).or_default().push(site);
    }
    ensure!(selected, "rename did not include selected identifier");
    let mut result = Proposal {
        new_name: new.to_owned(),
        old_name: old.context("no rename sites")?,
        edits: vec![],
        before: vec![],
        after: vec![],
    };
    for (path, mut sites) in groups {
        sites.sort_by_key(|s| (s.line, s.column));
        let mut shift = 0isize;
        let mut row = 0;
        for site in &sites {
            if site.line != row {
                shift = 0;
                row = site.line;
            }
            result.before.push(Position(path.clone(), row, site.column));
            result.after.push(Position(
                path.clone(),
                row,
                site.column
                    .checked_add_signed(shift)
                    .context("invalid rename position")?,
            ));
            shift += new.chars().count() as isize - site.text.chars().count() as isize;
        }
        result
            .edits
            .extend(hunks(&path, &idx.sources[&path].text, &sites)?);
    }
    ensure!(
        result.edits.len() <= 16 && serde_json::to_vec(&result.edits)?.len() <= 24000,
        "rename exceeds patch limit; no partial edits"
    );
    Ok(result)
}

pub(super) fn edits(idx: &Index, q: &Query, items: &[Value]) -> Result<Value> {
    let edits = Value::Array(proposal(idx, q, items)?.edits);
    ensure!(
        serde_json::to_vec(&edits.to_string())?.len() <= 12000,
        "rename exceeds planner context"
    );
    Ok(edits)
}

// The CLI verifies the inverse rename against a fresh analyzer after the
// approved edit. A new shadowed use, missing site or captured name aborts export.
pub struct Rename {
    session: Session,
    proposal: Proposal,
}

impl Rename {
    pub async fn prepare(repo: &Repo, job: &Job, root: &Path, input: &str) -> Result<Self> {
        ensure!(job.semantic, "enable semantic in the job to rename");
        let mut raw: Value = serde_json::from_str(input)?;
        let fields = raw.as_object_mut().context("expected rename query")?;
        ensure!(!fields.contains_key("action"), "omit action in --rename");
        fields.insert("action".into(), json!("rename_preview"));
        fields.entry("limit").or_insert(json!(50));
        let q: Query = serde_json::from_value(raw)?;
        let mut session = Session::new(repo, Some((job, root)))?;
        let preview = session.execute(&q).await?;
        let proposal = proposal(
            &session.index,
            &q,
            preview["items"]
                .as_array()
                .context("missing rename sites")?,
        )?;
        ensure!(
            job.editable
                .iter()
                .all(|p| proposal.before.iter().any(|site| site.0 == *p)),
            "editable must match the complete set of renamed files"
        );
        Ok(Self { session, proposal })
    }

    pub async fn run(&self, app: &Harness, check: &str) -> Result<Value> {
        let edits = &self.proposal.edits;
        let preview = app
            .run(json!({"name":"preview_patch_set","arguments":{"edits":edits}}))
            .await?;
        ensure!(
            preview["output"]["status"] == "preview",
            "rename preview failed"
        );
        let base = preview["output"]["base"]
            .as_str()
            .context("missing patch base")?;
        // The normal dispatcher owns approvals and all writes. A failed
        // baseline prevents an existing problem being hidden by the change.
        app.run(json!({"plan":{"steps":[
            {"id":"before","tool":"run_command","arguments":{"name":check},"expect":{"/verified":true,"/exit_code":0}},
            {"id":"rename","tool":"apply_patch_set","arguments":{"base":base,"edits":edits},"depends_on":["before"],"expect":{"/verified":true}},
            {"id":"after","tool":"run_command","arguments":{"name":check},"depends_on":["rename"],"expect":{"/verified":true,"/exit_code":0}}
        ]}})).await
    }

    pub async fn verify(mut self) -> Result<Value> {
        let Position(path, line, column) = &self.proposal.after[0];
        let q = Query {
            action: Action::RenamePreview,
            path: path.clone(),
            line: *line,
            column: *column,
            limit: Some(50),
            new_name: Some(self.proposal.old_name.clone()),
        };
        let preview = self.session.execute(&q).await?;
        let reverse = proposal(
            &self.session.index,
            &q,
            preview["items"]
                .as_array()
                .context("missing inverse sites")?,
        )?;
        ensure!(
            reverse.old_name == self.proposal.new_name
                && reverse.before == self.proposal.after
                && reverse.after == self.proposal.before,
            "rename changed symbol bindings; patch withheld"
        );
        Ok(
            json!({"old_name":self.proposal.old_name,"new_name":reverse.old_name,
            "sites":reverse.before.len(),"inverse_verified":true}),
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::index::Source;

    fn call(line: usize) -> Site {
        Site {
            path: "lib.rs".into(),
            line,
            column: 1,
            end_line: line,
            end_column: 4,
            text: "old".into(),
            new_text: "new".into(),
        }
    }

    #[test]
    fn repeated_lines_merge_their_unique_context_and_preserve_other_occurrences() -> Result<()> {
        let src = "fn a(){\nold();\nold();\n}\nfn b(){\nold();\n}\n";
        let edits = hunks("lib.rs", src, &[call(2), call(3)])?;
        assert_eq!(edits.len(), 1);
        let after = src.replacen(
            edits[0]["old_text"].as_str().unwrap(),
            edits[0]["new_text"].as_str().unwrap(),
            1,
        );
        assert_eq!(after, "fn a(){\nnew();\nnew();\n}\nfn b(){\nold();\n}\n");
        assert!(hunks("lib.rs", src, &[call(2), call(2)]).is_err());
        assert!(hunks("lib.rs", &"old();\n".repeat(100), &[call(50)]).is_err());
        Ok(())
    }

    #[test]
    fn oversized_planner_payload_is_rejected_whole_even_if_cli_can_review_it() -> Result<()> {
        let path = String::from("lib.rs");
        let text = format!("old(); // {}\n", "x".repeat(9000));
        let idx = Index {
            commit: String::new(),
            sources: BTreeMap::from([(path.clone(), Source { text, facts: None })]),
            editable: vec![path.clone()],
            dir: None,
        };
        let q = Query {
            action: Action::RenameEdits,
            path,
            line: 1,
            column: 2,
            new_name: Some("new".into()),
            limit: None,
        };
        let mut item = json!({"path":"lib.rs","line":1,"column":1,"end_line":1,"end_column":4,"text":"old","new_text":"new"});
        assert_eq!(
            proposal(&idx, &q, std::slice::from_ref(&item))?.edits.len(),
            1
        );
        assert!(edits(&idx, &q, std::slice::from_ref(&item)).is_err());
        item["new_text"] = json!("new(); other");
        assert!(proposal(&idx, &q, &[item]).is_err());
        Ok(())
    }
}
