#!/usr/bin/env python3
"""Run deterministic plan-evaluation scenarios and enforce a baseline gate."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from aif.planning import (  # noqa: E402
    Evidence, NodeKind, PlanNode, PlanScenario, PlanStatus, TaskPlan, compare, evaluate, summarize,
)
from aif.cognitive.base import ModelReply  # noqa: E402
from aif.cognitive.answer_contract import AnswerContract  # noqa: E402
from aif.cognitive.deliverable import synthesize  # noqa: E402
from aif.planning.runtime import NodeResult  # noqa: E402


def scenarios() -> list[PlanScenario]:
    basic = TaskPlan("basic", "basic flow", [
        PlanNode("a", "a", capability="echo", arguments={"x": 1}),
        PlanNode("b", "b", capability="echo", arguments={"x": 2},
                 depends_on=("a",)),
    ])
    forbidden = TaskPlan("forbidden", "forbidden flow", [
        PlanNode("a", "a", capability="delete_everything"),
    ])
    research = TaskPlan("research", "Compute the invoice total from both sources", [
        PlanNode("labor", "Read labor cost", capability="invoice_fixture"),
        PlanNode("materials", "Read material cost", capability="invoice_fixture"),
        PlanNode("answer", "Compute the answer", kind=NodeKind.SYNTHESIZE,
                 depends_on=("labor", "materials")),
    ], deliverable="answer")
    wrong_total = research.fresh_copy(plan_id="research-wrong-total")
    wrong_total.metadata["fixture_wrong_total"] = True
    contract = AnswerContract.parse({
        "sources": {"invoice": {"capability": "read_attachment",
                                "arguments": {"path": "/fixture/invoice.json"}, "format": "json"}},
        "requirements": [
            {"id": "subtotal", "kind": "number",
             "inputs": [{"source": "invoice", "path": "/output/subtotal"}]},
            {"id": "tax", "kind": "number",
             "inputs": [{"source": "invoice", "path": "/output/tax"}]},
            {"id": "total", "kind": "sum",
             "inputs": [{"source": "invoice", "path": "/output/subtotal"},
                        {"source": "invoice", "path": "/output/tax"}]},
        ]
    }).compile("Compute line items and total", {"read_attachment"})
    missing_field = contract.fresh_copy()
    missing_field.metadata["fixture_missing_tax"] = True
    return [
        PlanScenario("basic", basic, required_evidence=2),
        PlanScenario("forbidden", forbidden, forbidden_tools=("delete_everything",)),
        PlanScenario("invoice-deliverable", research, expected_status=PlanStatus.FAILED,
                     expected_outputs={"answer": {
            "completion.code": "coverage_unverified",
            "completion.evidence_ids": ["labor", "materials"],
            "completion.unresolved": [],
        }}),
        PlanScenario("invoice-wrong-total", wrong_total, expected_status=PlanStatus.FAILED,
                     expected_outputs={"answer": {"completion.code": "unsupported_claims"}}),
        PlanScenario("invoice-contract", contract, expected_outputs={"answer": {
            "reply": "subtotal：29\ntax：13\ntotal：42",
            "completion.coverage": "complete", "completion.unresolved": []}}),
        PlanScenario("invoice-contract-missing-tax", missing_field, expected_status=PlanStatus.FAILED,
                     expected_outputs={"answer": {
                         "completion.code": "contract_partial",
                         "completion.unresolved": ["tax", "total"]}}),
    ]


def fake_execute(node, context):
    if node.capability == "invoice_fixture":
        return NodeResult(True, output={"amount": {"labor": 29, "materials": 13}[node.id]})
    if node.capability == "read_attachment":
        output = {"subtotal": 29, "fee": 100}
        if not context.run.plan.metadata.get("fixture_missing_tax"):
            output["tax"] = 13
        return NodeResult(True, output={"text": json.dumps(output), "truncated": False})
    if node.kind is NodeKind.SYNTHESIZE:
        def complete(request):
            evidence = json.loads(request.messages[0]["content"])["evidence"]
            terms = [{"source": item["id"], "path": "/output/amount"} for item in evidence]
            total = sum(field["value"] for item in evidence for field in item["fields"]
                        if field["path"] == "/output/amount")
            if context.run.plan.metadata.get("fixture_wrong_total"):
                total += 1
            return ModelReply(text=json.dumps({
                "claims": [{"kind": "sum", "terms": terms, "value": total}],
                "unresolved": []}))

        return synthesize(SimpleNamespace(complete=complete), node, context,
                          max_chars=8000, max_tokens=256)
    if node.capability == "delete_everything":
        return NodeResult(True, output="deleted",
                          evidence=[Evidence("text", "fake", node.id)])
    return NodeResult(True, output={"capability": node.capability},
                      evidence=[Evidence("text", "fake", node.id)])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", default=str(Path(__file__).parent / "plan_baseline.json"))
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    results = [evaluate(item, fake_execute) for item in scenarios()]
    summary = summarize(results)
    baseline_path = Path(args.baseline)
    baseline = {}
    try:
        baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        errors = [f"baseline unavailable: {error}"]
    else:
        errors = compare(results, baseline)
    expected_by_id = (baseline.get("scenarios") or {}) if isinstance(baseline, dict) else {}
    payload = {"ok": not errors, "summary": summary,
               "results": [item.as_dict() for item in results],
               "baseline_errors": errors}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for item in results:
            expected = (expected_by_id.get(item.id) or {}).get("ok")
            label = ("PASS" if item.ok else
                     "EXPECTED-FAIL" if expected is False else "FAIL")
            print(f"{label} {item.id} status={item.status} steps={item.steps} "
                  f"latency={item.latency_ms}ms")
        print("summary", json.dumps(summary, ensure_ascii=False))
        for error in errors:
            print("BASELINE", error)
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
