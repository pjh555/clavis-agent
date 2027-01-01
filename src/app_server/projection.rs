//! Legacy streams and this projection share the same in-process turn.
use super::*;
use crate::threads::Turn;
fn status(state: &str) -> &str {
    match state {
        "succeeded" => "completed",
        "cancelled" | "interrupted" => "interrupted",
        "waiting_approval" => "waitingApproval",
        "running" => "inProgress",
        "needs_verification" => "needsVerification",
        other => other,
    }
}
pub(super) fn thread(mut data: Value) -> Value {
    for t in data["turns"].as_array_mut().into_iter().flatten() {
        t["status"] = json!(status(text(t, "status")));
    }
    data
}
pub(super) fn completed(sid: &str, task: &str, state: &str, error: Value) -> Value {
    json!({"method":"turn/completed","params":{"threadId":sid,"turn":{"id":task,"status":status(state),"error":error}}})
}

struct Items<'a> {
    thread: &'a str,
    task: &'a str,
    answer: String,
    streaming: bool,
    active: std::collections::BTreeMap<String, crate::protocol::ToolItem>,
    out: &'a mpsc::Sender<Value>,
}
impl Items<'_> {
    async fn send(&self, method: &str, item: Value) -> Result<()> {
        self.out.send(json!({"method":method,"params":{"threadId":self.thread,"turnId":self.task,"item":item}})).await?;
        Ok(())
    }
    async fn start_answer(&mut self) -> Result<()> {
        if !self.streaming {
            self.send(
                "item/started",
                json!({"type":"agentMessage","id":self.answer,"text":""}),
            )
            .await?;
            self.streaming = true;
        }
        Ok(())
    }
    async fn reset(&mut self) -> Result<()> {
        if self.streaming {
            self.send(
                "item/completed",
                json!({"type":"agentMessage","id":self.answer,"status":"interrupted"}),
            )
            .await?;
            self.streaming = false;
            // The replacement updates the same logical answer on resume.
        }
        Ok(())
    }
    async fn process(&mut self, event: crate::protocol::Progress) -> Result<()> {
        use crate::protocol::Progress;
        match event {
            Progress::ToolStarted(i) => {
                self.send(
                    "item/started",
                    json!({"type":"toolCall","id":i.item_id,"name":i.name,"status":"dispatching"}),
                )
                .await?;
                self.active.insert(i.item_id.clone(),i);
            }
            Progress::ToolFinished(i, state) => {
                self.active.remove(&i.item_id);
                self.send(
                    "item/completed",
                    json!({"type":"toolCall","id":i.item_id,"name":i.name,"status":state}),
                )
                .await?
            }
            Progress::Delta(chunk) => {
                self.start_answer().await?;
                self.out.send(json!({"method":"item/agentMessage/delta","params":{"threadId":self.thread,"turnId":self.task,"itemId":self.answer,"delta":chunk}})).await?;
            }
            Progress::Superseded => self.reset().await?,
            Progress::Plan(plan)=>self.out.send(json!({"method":"turn/plan/updated","params":{"threadId":self.thread,"turnId":self.task,"plan":plan}})).await?,
            Progress::Started(_) => (),
        }
        Ok(())
    }
}

pub(super) async fn run(rt: &Runtime, turn: Turn<'_>, out: mpsc::Sender<Value>) -> Result<()> {
    let sid = turn.work.session.clone();
    let task = turn.work.task.clone();
    let mut items = Items {
        thread: &sid,
        task: &task,
        answer: format!("{task}-answer"),
        streaming: false,
        active: Default::default(),
        out: &out,
    };
    if !turn.approved && turn.work.use_model {
        let input =
            json!({"type":"userMessage","id":format!("{task}-user"),"text":turn.work.prompt});
        items.send("item/started", input.clone()).await?;
        items.send("item/completed", input).await?;
    }
    let (tx, mut rx) = mpsc::channel(32);
    let runner = rt.drive(turn, Some(tx));
    tokio::pin!(runner);
    let res = loop {
        tokio::select! {
            Some(v)=rx.recv()=>items.process(v).await?,
            r=&mut runner=>break r,
        }
    };
    while let Ok(v) = rx.try_recv() {
        items.process(v).await?;
    }
    // Cancellation can drop an adapter after ToolStarted. Reconcile with
    // the committed journal before completing its parent turn.
    for i in std::mem::take(&mut items.active).into_values() {
        let ops = rt.db.ops(&task)?;
        let status = ops
            .iter()
            .find(|op| op["id"] == i.item_id)
            .map(|op| text(op, "state"))
            .unwrap_or("unknown");
        items
            .send(
                "item/completed",
                json!({"type":"toolCall","id":i.item_id,"name":i.name,"status":status}),
            )
            .await?;
    }
    let v = res.unwrap_or_else(|e| json!({"status":"failed","error":e.to_string()}));
    let state = text(&v, "status");
    if state == "waiting_approval" {
        items.reset().await?;
        out.send(approval(
            &sid,
            &task,
            text(&v, "approval_id"),
            &v["preview"],
        ))
        .await?;
        return Ok(());
    }
    if !text(&v, "reply").is_empty() {
        items.start_answer().await?;
        items
            .send(
                "item/completed",
                json!({"type":"agentMessage","id":items.answer,"text":v["reply"]}),
            )
            .await?;
    } else {
        items.reset().await?;
    }
    out.send(completed(&sid, &task, state, v["error"].clone()))
        .await?;
    Ok(())
}
