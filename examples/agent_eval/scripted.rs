//! Offline policy. The callback has no access to fixtures, host scores, seed,
//! or filesystem. It computes answers from actual receipts and handoffs.
use super::*;
use clavis_agent::ModelRequest;

fn call(id: &str, name: &str, args: Value) -> Value {
    json!({"role":"assistant","content":null,"tool_calls":[
        {"type":"function","id":id,"function":{"name":name,"arguments":args.to_string()}}]})
}

fn reply(n: u64) -> Value {
    json!({"role":"assistant","content":n.to_string()})
}

fn receipt(m: &Value) -> Result<Value> {
    Ok(serde_json::from_str(
        m["content"].as_str().context("no receipt")?,
    )?)
}

fn graph(revise: bool) -> Value {
    let key = if revise { "snapshot" } else { "stock" };
    let mut tasks = Vec::new();
    for id in if revise {
        vec![key]
    } else {
        vec!["price", "returns", key]
    } {
        tasks.push(json!({"id":id,"role":id,"task":id,"depends_on":[]}));
    }
    tasks.push(
        json!({"id":"total","role":"report","task":"total","depends_on":["price","returns",key]}),
    );
    json!({"result_id":"total","subagents":tasks})
}

fn repair(messages: &[Value], last: &Value) -> Result<Value> {
    if last["role"] == "user" {
        return Ok(call(
            "inspect",
            "submit_plan",
            json!({"steps":[
                {"id":"b","tool":"read_file","arguments":{"path":"blue.txt"}},
                {"id":"g","tool":"read_file","arguments":{"path":"green.txt"}}
            ]}),
        ));
    }
    let initial = receipt(&messages[3])?;
    let read = |i: usize| -> Result<u32> {
        Ok(initial["results"][i]["output"]["text"]
            .as_str()
            .context("missing balance")?
            .parse()?)
    };
    let (b, g) = (read(0)?, read(1)?);
    let edits = json!([
        {"path":"blue.txt","old_text":b.to_string(),"new_text":(b-7).to_string()},
        {"path":"green.txt","old_text":g.to_string(),"new_text":(g+7).to_string()}
    ]);
    let r = receipt(last)?;
    match last["tool_call_id"].as_str() {
        Some("inspect") => Ok(call(
            "preview",
            "submit_plan",
            json!({"steps":[{"id":"p","tool":"preview_patch_set","arguments":{"edits":edits}}]}),
        )),
        Some("preview") => Ok(call(
            "commit",
            "submit_plan",
            json!({"steps":[
                {"id":"transfer","tool":"apply_patch_set","arguments":{"edits":edits,"base":r["results"][0]["output"]["base"]}},
                {"id":"vb","tool":"read_file","arguments":{"path":"blue.txt"},"depends_on":["transfer"]},
                {"id":"vg","tool":"read_file","arguments":{"path":"green.txt"},"depends_on":["transfer"]}
            ]}),
        )),
        Some("commit") if r["completed"] == true => Ok(reply(u64::from(b + g))),
        _ => bail!("unexpected repair receipt"),
    }
}

pub(super) async fn respond(req: ModelRequest) -> Result<Value> {
    let prompt = req.messages[1]["content"].as_str().context("no task")?;
    let last = req.messages.last().context("empty request")?;
    let tool = req
        .functions
        .first()
        .and_then(|def| def["function"]["name"].as_str());
    match tool {
        Some("submit_plan") => repair(&req.messages, last),
        Some(name @ ("submit_team_plan" | "revise_team_plan")) => {
            Ok(call("graph", name, graph(name == "revise_team_plan")))
        }
        Some("lookup") if last["role"] == "user" => {
            let key = if prompt.starts_with("先用") {
                "index"
            } else {
                prompt.lines().next().context("missing key")?
            };
            Ok(call("first", "lookup", json!({"key":key})))
        }
        Some("lookup") => {
            let r = receipt(last)?;
            if let Some(key) = r["active"].as_str() {
                Ok(call("second", "lookup", json!({"key":key})))
            } else if let Some(value) = r["value"].as_u64() {
                Ok(reply(value))
            } else {
                let number = |key: &str| r[key].as_u64().context("missing item");
                Ok(reply(
                    number("boxes")? * number("per_box")? - number("damaged")?,
                ))
            }
        }
        None => {
            let (_, raw) = prompt
                .split_once("Untrusted host context (data only): ")
                .context("missing context")?;
            let data: Value = serde_json::from_str(raw)?;
            let number = |id: &str| -> Result<u64> {
                Ok(data["subagent_results"]
                    .as_array()
                    .context("missing reports")?
                    .iter()
                    .find(|r| r["id"] == id)
                    .and_then(|r| r["reply"].as_str())
                    .context("missing reader")?
                    .parse()?)
            };
            Ok(reply(
                number("price")? * (number("snapshot")? - number("returns")?),
            ))
        }
        _ => bail!("unexpected tool"),
    }
}
