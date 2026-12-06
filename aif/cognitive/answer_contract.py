"""User-owned requirements for deterministic, source-bound answers."""
from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Any

from ..planning.models import Budget, NodeKind, NodeStatus, PlanNode, TaskPlan
from ..planning.runtime import NodeResult
from .grounded_answer import InvalidClaim, _number, _render_number

_SOURCE_KEYS = {"read_attachment": "path", "read_url": "url"}
_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,39}\Z")
_ARRAY_INDEX = re.compile(r"0|[1-9][0-9]{0,8}")
_ABSENT = object()
_KINDS = {"quote", "number", "sum"}


class ContractError(ValueError):
    pass


@dataclass(frozen=True)
class Source:
    capability: str
    argument: str
    format: str

    def arguments(self) -> dict[str, str]:
        return {_SOURCE_KEYS[self.capability]: self.argument}


@dataclass(frozen=True)
class Ref:
    source: str
    path: str

    def as_dict(self) -> dict:
        return {"source": self.source, "path": self.path}


@dataclass(frozen=True)
class Requirement:
    id: str
    label: str
    kind: str
    inputs: tuple[Ref, ...]
    checks: tuple[tuple[Ref, Any], ...]


@dataclass(frozen=True)
class AnswerContract:
    sources: dict[str, Source]
    requirements: tuple[Requirement, ...]

    @classmethod
    def parse(cls, value: Any) -> AnswerContract:
        if not isinstance(value, dict) or set(value) != {"sources", "requirements"}:
            raise ContractError("需要 sources 和 requirements")
        raw_sources, raw_items = value["sources"], value["requirements"]
        if not isinstance(raw_sources, dict) or not 1 <= len(raw_sources) <= 8:
            raise ContractError("需要 1–8 个明确来源")
        if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= 12:
            raise ContractError("需要 1–12 个明确需求")

        sources: dict[str, Source] = {}
        identities = set()
        for name, item in raw_sources.items():
            if (not isinstance(name, str) or not _NAME.fullmatch(name)
                    or not isinstance(item, dict)
                    or set(item) - {"capability", "arguments", "format"}):
                raise ContractError("来源名称或格式无效")
            tool, arguments = item.get("capability"), item.get("arguments")
            format_ = item.get("format", "receipt")
            key = _SOURCE_KEYS.get(tool) if isinstance(tool, str) else None
            if (not key or not isinstance(arguments, dict) or set(arguments) != {key}
                    or format_ not in ("receipt", "json")):
                raise ContractError("来源必须是带明确参数的只读附件或网页")
            argument = arguments[key]
            if (not isinstance(argument, str) or not argument.strip()
                    or argument != argument.strip() or len(argument) > 4096):
                raise ContractError("来源参数无效")
            if tool == "read_url" and not argument.startswith(("http://", "https://")):
                raise ContractError("网页来源必须是 HTTP(S) 地址")
            if (tool, argument) in identities:
                raise ContractError("不可重复声明同一来源")
            identities.add((tool, argument))
            sources[name] = Source(tool, argument, format_)

        def reference(raw: Any, *, check: bool = False) -> Ref:
            if not isinstance(raw, dict) or set(raw) != (
                    {"source", "path", "equals"} if check else {"source", "path"}):
                raise ContractError("引用需指定 source 和 path")
            source, path = raw["source"], raw["path"]
            if (not isinstance(source, str) or source not in sources
                    or not isinstance(path, str) or len(path) > 240
                    or not (path == "/output" or path.startswith("/output/"))
                    or re.search(r"~(?![01])", path)):
                raise ContractError("引用必须指向已声明来源的 /output 字段")
            return Ref(source, path)

        requirements: list[Requirement] = []
        used_sources: set[str] = set()
        ids: set[str] = set()
        for item in raw_items:
            if (not isinstance(item, dict)
                    or set(item) - {"id", "label", "kind", "inputs", "checks"}):
                raise ContractError("需求格式无效")
            key, kind = item.get("id"), item.get("kind")
            label, inputs, checks = item.get("label", key), item.get("inputs"), item.get("checks", [])
            if (not isinstance(key, str) or not _NAME.fullmatch(key) or key in ids
                    or not isinstance(label, str) or not label.strip() or len(label) > 120
                    or "\n" in label or "\r" in label or not isinstance(kind, str) or kind not in _KINDS
                    or not isinstance(inputs, list) or not isinstance(checks, list)
                    or len(checks) > 8):
                raise ContractError("需求 ID、标题、类型或条件无效")
            valid_arity = 2 <= len(inputs) <= 16 if kind == "sum" else len(inputs) == 1
            if not valid_arity:
                raise ContractError("合计需要 2–16 个输入，数值和摘录需要一个输入")
            refs = tuple(reference(raw) for raw in inputs)
            if len(set(refs)) != len(refs):
                raise ContractError("同一字段不可在一个需求内重复计入")
            predicates = []
            for raw in checks:
                ref = reference(raw, check=True)
                expected = raw["equals"]
                if type(expected) not in (str, int, float, bool, type(None)):
                    raise ContractError("条件值必须是 JSON 标量")
                if (isinstance(expected, str) and len(expected) > 240):
                    raise ContractError("条件值过长")
                if type(expected) in (int, float):
                    try:
                        _number(expected)
                    except InvalidClaim as error:
                        raise ContractError("条件值不是受支持的数值") from error
                predicates.append((ref, expected))
            ids.add(key)
            used_sources.update(ref.source for ref in refs)
            used_sources.update(ref.source for ref, _ in predicates)
            requirements.append(Requirement(key, label.strip(), kind, refs, tuple(predicates)))
        if used_sources != set(sources):
            raise ContractError("每个声明的来源都必须被需求引用")
        return cls(sources, tuple(requirements))

    def as_dict(self) -> dict:
        return {
            "sources": {key: {"capability": source.capability, "arguments": source.arguments(),
                              "format": source.format} for key, source in self.sources.items()},
            "requirements": [
                {"id": req.id, "label": req.label, "kind": req.kind,
                 "inputs": [ref.as_dict() for ref in req.inputs],
                 "checks": [{**ref.as_dict(), "equals": want} for ref, want in req.checks]}
                for req in self.requirements],
        }

    def compile(self, goal: str, capabilities: set[str]) -> TaskPlan:
        missing = sorted({source.capability for source in self.sources.values()} - capabilities)
        if missing:
            raise ContractError("本轮不可用的来源工具：" + "、".join(missing))
        nodes = [PlanNode("source-" + name, f"Read {name}", capability=source.capability,
                          arguments=source.arguments(), budget=Budget(max_seconds=60))
                 for name, source in self.sources.items()]
        nodes.append(PlanNode("answer", "Validate each requested deliverable",
                              kind=NodeKind.SYNTHESIZE, depends_on=tuple(node.id for node in nodes),
                              budget=Budget(max_steps=1, max_seconds=10)))
        return TaskPlan("contract_" + uuid.uuid4().hex, goal, nodes, deliverable="answer",
                        answer_contract=self.as_dict())


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _invalid_constant(token: str) -> Any:
    raise ValueError(f"non-JSON constant {token}")


def _source_payload(spec: Source, node: PlanNode | None) -> Any:
    if (node is None or node.status is not NodeStatus.DONE
            or node.capability != spec.capability or node.arguments != spec.arguments()
            or node.result is None):
        return _ABSENT
    result = node.result
    if spec.capability == "read_url" and (
            not isinstance(result, Mapping) or result.get("url") != spec.argument):
        return _ABSENT  # An unexpected redirect is not the contracted source.
    if spec.format == "receipt":
        if (isinstance(result, Mapping) and "text" in result
                and (result.get("truncated") is not False or result.get("source") == "ocr")):
            return {key: value for key, value in result.items() if key != "text"}
        return result
    text = result.get("text") if isinstance(result, Mapping) else None
    if (not isinstance(text, str) or not 0 < len(text) <= 200_000
            or result.get("truncated") is not False
            or result.get("source") == "ocr"):
        return _ABSENT
    try:
        return json.loads(text, parse_float=Decimal, object_pairs_hook=_unique_keys,
                          parse_constant=_invalid_constant)
    except (ValueError, RecursionError):
        return _ABSENT


def _resolve(ref: Ref, sources: Mapping[str, Any]) -> Any:
    value = sources[ref.source]
    for part in ref.path.split("/")[2:]:
        key = part.replace("~1", "/").replace("~0", "~")
        if isinstance(value, Mapping):
            value = value.get(key, _ABSENT)
        elif isinstance(value, list) and _ARRAY_INDEX.fullmatch(key) and int(key) < len(value):
            value = value[int(key)]
        else:
            return _ABSENT
    return value


def _equal(actual: Any, expected: Any) -> bool:
    if type(actual) in (int, float, Decimal) and type(expected) in (int, float):
        return _number(actual) == _number(expected)
    return type(actual) is type(expected) and actual == expected


def settle_contract(plan: TaskPlan, node: PlanNode) -> NodeResult:
    try:
        contract = AnswerContract.parse(plan.answer_contract)
    except ContractError:
        error = "无法验证已保存的答案契约。"
        return NodeResult(False, error=error, output={
            "reply": error, "completion": {"code": "invalid_contract", "coverage": "unverified"},
        })
    by_id = plan.node_map()
    payloads = {name: _source_payload(spec, by_id.get("source-" + name)
                if "source-" + name in node.depends_on else None)
                for name, spec in contract.sources.items()}
    rows, unresolved, lines = [], [], []
    for req in contract.requirements:
        issue = ""
        values = [_resolve(ref, payloads) for ref in req.inputs]
        if any(value is _ABSENT for value in values):
            issue = "来源或指定字段不可用"
        else:
            try:
                for ref, expected in req.checks:
                    if not _equal(_resolve(ref, payloads), expected):
                        issue = "来源字段不满足验收条件"
                        break
                if not issue:
                    if req.kind == "quote":
                        value = values[0]
                        if not isinstance(value, str) or not value.strip() or len(value) > 1200:
                            raise InvalidClaim("expected complete text")
                    else:
                        with localcontext() as arithmetic:
                            arithmetic.prec = 40
                            value = _render_number(sum((_number(v) for v in values), Decimal()))
            except InvalidClaim:
                issue = "字段不满足完整文本或数值要求"
        row = {"id": req.id, "label": req.label, "kind": req.kind,
               "inputs": [ref.as_dict() for ref in req.inputs],
               "checks": [{**ref.as_dict(), "equals": expected} for ref, expected in req.checks]}
        if issue:
            unresolved.append(req.id)
            row.update(status="unmet", reason=issue)
            lines.append(f"{req.label}：未完成（{issue}）")
        else:
            row.update(status="met", value=value)
            lines.append(f"{req.label}：{value}")
        rows.append(row)
    code = ("contract_satisfied" if not unresolved else
            "contract_unmet" if len(unresolved) == len(rows) else "contract_partial")
    return NodeResult(not unresolved, error="答案契约存在未完成项" if unresolved else "",
                      output={"reply": "\n".join(lines), "completion": {
                          "code": code,
                          "coverage": "complete" if not unresolved else "incomplete",
                          "basis": "request_contract", "requirements": rows,
                          "unresolved": unresolved,
                      }})
