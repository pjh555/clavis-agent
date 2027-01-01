use super::*;
use tokio::time::sleep;

const GOAL: &str = "计算本周净收入，公式是 price × (stock − returns)。第一批同时安排 price、stock、returns 各查询自己同名的键。仅当 stock 失败时，改派 snapshot 查 snapshot 键替代 stock。每位查询者只调用一次 lookup，只返回查到的十进制整数。最后由 report 直接依赖三个成功的查询，计算结果，只返回十进制整数。";

fn role<'a>(rows: &'a Value, field: &str, name: &str) -> Option<&'a Value> {
    rows.as_array()?.iter().find(|row| row[field] == name)
}

fn fan_in(nodes: &Value, third: &str) -> bool {
    let Some(report) = role(nodes, "role", "report") else {
        return false;
    };
    let Some(deps) = report["depends_on"].as_array() else {
        return false;
    };
    nodes.as_array().is_some_and(|v| v.len() == 4)
        && deps.len() == 3
        && ["price", "returns", third].iter().all(|name| {
            role(nodes, "role", name)
                .is_some_and(|v| v["depends_on"] == json!([]) && deps.contains(&v["id"]))
        })
}

// A dropped evaluation (including a timeout) must not leave an active team.
struct Shutdown<'a>(&'a Harness);
impl Drop for Shutdown<'_> {
    fn drop(&mut self) {
        self.0.shutdown();
    }
}

impl Lab {
    pub(super) async fn dispatch(&self, state: &Path) -> Result<Value> {
        let price = 5 + self.seed % 17;
        let stock = 70 + self.seed % 81;
        let returns = 3 + self.seed % 13;
        let values = [("price", price), ("returns", returns), ("snapshot", stock)];
        let reads = Reads::default();
        let tool = reads.tool(
            values
                .map(|(key, value)| (key.to_owned(), json!({"value":value})))
                .into(),
        )?;
        let app = self.open(state, Some(tool))?;
        let _guard = Shutdown(&app);
        let mut roles = vec![
            json!({"id":"report","mode":"discussion","required":true,"description":"计算净收入"}),
        ];
        for key in ["price", "stock", "returns", "snapshot"] {
            roles.push(json!({"id":key,"required":matches!(key,"price"|"returns"),"description":format!("只查询 {key}"),"mode":"read_only","allowed_tools":["lookup"]}));
        }
        let ack=app.auto_team(json!({"goal":GOAL,"roles":roles,"max_agents":4,"allowed_tools":["lookup"],"max_parallel":3,
            "timeout_ms":180000,"adapt":{"when":"on_failure","max_revisions":1}})).await?;
        let team = ack["team_id"].as_str().context("missing team")?;
        let r = loop {
            let status = app.team_status(team)?;
            if status["status"] != "running" {
                break status;
            }
            sleep(Duration::from_millis(if self.models.is_some() {
                100
            } else {
                10
            }))
            .await;
        };
        let change = &r["adapt"]["history"][0];
        let before = &change["before"];
        let after = &r["decomposition"]["plan"]["subagents"];
        let failed = role(before, "role", "stock").unwrap_or(&Value::Null);
        let mut journal = reads.matches(&app, &failed["task_id"], &[("stock", "failed")])?;
        let mut preserved = true;
        let mut replies = true;
        for (key, want) in values {
            let row = role(&r["results"], "name", key).unwrap_or(&Value::Null);
            journal &= reads.matches(&app, &row["task_id"], &[(key, "succeeded")])?;
            replies &= answer(row, want);
            if key != "snapshot" {
                preserved &= role(before, "role", key).is_some_and(|orig| {
                    orig["status"] == "succeeded"
                        && row["task_id"].is_string()
                        && row["task_id"] == orig["task_id"]
                        && row["id"] == orig["id"]
                });
            }
        }
        Ok(score(
            &r,
            "net_revenue",
            price * (stock - returns),
            json!({
                "dependencies":fan_in(before,"stock") && fan_in(after,"snapshot"),
                "revision":change["decision"]=="applied" && change["trigger"]=="failure" && failed["status"]=="failed" && r["usage"]["revision_rounds"]==1,
                "preserved":preserved,
                "journal":journal && r["usage"]["tool_attempts"]==4,
                "handoffs":replies
            }),
        ))
    }
}
