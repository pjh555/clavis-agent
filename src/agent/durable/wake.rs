//! A single weakly-owned timer reads the earliest persisted wake. A waiting
//! team holds neither a runtime reference nor a worker slot. Every transition
//! goes through the same admission and generation checks as a manual resume.
use super::*;
use std::sync::Arc;
use tokio::sync::Notify;

#[derive(Default)]
pub(crate) struct ActiveTeams {
    pub(super) live: Mutex<HashMap<String, Control>>,
    pub(super) changed: Arc<Notify>,
    single: Arc<tokio::sync::Mutex<()>>,
}
impl Drop for ActiveTeams {
    fn drop(&mut self) {
        self.changed.notify_one();
    }
}

enum Next {
    Idle,
    Delay(Duration),
    Ready,
}

fn step(rt: &App) -> Result<Next> {
    let Some((team, due)) = rt.db.next_team_wake()? else {
        return Ok(Next::Idle);
    };
    let ms = due.saturating_sub(now_ms());
    if ms > 0 {
        // Re-read wall time after clock changes, even for multi-hour goals.
        return Ok(Next::Delay(Duration::from_millis(ms.min(60_000) as u64)));
    }
    let snapshot = rt.db.team_snapshot(&team)?;
    if snapshot.status != "scheduled" {
        return Ok(Next::Ready);
    }
    let epoch = snapshot.generation;
    match resume_saved(rt, &team, snapshot) {
        Ok(response) if response["status"] == "busy" => Ok(Next::Delay(Duration::from_secs(1))),
        Ok(_) => Ok(Next::Ready),
        Err(error) => {
            if rt.shutdown.is_cancelled() {
                return Ok(Next::Idle);
            }
            // A changed workspace or revoked scope requires human review.
            // Disarm once, never spend the budget polling an invalid graph.
            if rt.db.disarm_team(&team, epoch, true)? {
                tracing::warn!(%error,%team,"automatic team admission blocked");
            }
            Ok(Next::Ready)
        }
    }
}

pub(crate) fn start_scheduler(rt: &App) {
    let Ok(guard) = rt.teams.single.clone().try_lock_owned() else {
        return;
    };
    let changed = rt.teams.changed.clone();
    let shutdown = rt.shutdown.clone();
    let weak = Arc::downgrade(rt);
    tokio::spawn(async move {
        let _guard = guard;
        while !shutdown.is_cancelled() {
            let next = {
                let Some(rt) = weak.upgrade() else { return };
                step(&rt)
            };
            let delay = match next {
                Ok(Next::Ready) => {
                    tokio::task::yield_now().await;
                    continue;
                }
                Ok(Next::Idle) => None,
                Ok(Next::Delay(d)) => Some(d),
                Err(error) => {
                    tracing::warn!(%error,"failed to read automatic team queue");
                    Some(Duration::from_secs(5))
                }
            };
            tokio::select! {
                _=shutdown.cancelled()=>return,
                _=changed.notified()=>{},
                _=tokio::time::sleep(delay.unwrap_or_default()),if delay.is_some()=>{},
            }
        }
    });
}
