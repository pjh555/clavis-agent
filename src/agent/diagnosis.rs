//! One failure classification for adaptive planners, bounded alternate
//! workers and status projections. It never turns an unknown effect into a retry.
use super::*;

pub(super) fn classify(outcome: &Value) -> Option<&'static str> {
    let status = text(outcome, "status");
    let code = text(outcome, "error_code");
    match (status, code) {
        ("succeeded" | "pending" | "running" | "reviewing" | "", _) => None,
        ("cancelled" | "rejected" | "paused" | "waiting_approval", _) => Some("host_control"),
        ("needs_reconciliation" | "interrupted", _)
        | (_, "team_worker_interrupted" | "team_review_file_changed" | "team_write_needs_review") => {
            Some("reconcile_effects")
        }
        (_, "dependency_failed") => Some("blocked_dependency"),
        (_, "team_review_invalid" | "team_review_interrupted") => Some("review_unavailable"),
        (_, "team_review_rejected" | "team_output_mismatch") => Some("candidate_rejected"),
        (_, "budget_exhausted" | "deadline_exceeded" | "team_deadline") => Some("budget_limit"),
        (_, "context_limit") => Some("context_limit"),
        ("failed", "execution_failed")
            if outcome["usage"]["tool_attempts"] == 0 && outcome["suspended"] != true =>
        {
            Some("before_dispatch")
        }
        ("needs_verification", _) => Some("insufficient_evidence"),
        _ => Some("manual_inspection"),
    }
}
