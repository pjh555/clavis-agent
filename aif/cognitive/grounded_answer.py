"""Bounded evidence export and deterministic fact rendering."""
from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from decimal import Decimal, localcontext
from itertools import islice
from typing import Any

_FIELD_LIMIT = 32
_CLAIM_LIMIT = 12
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]{0,23})(?:\.[0-9]{1,12})?\Z")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


@dataclass(frozen=True)
class Field:
    value: str | int | float | bool
    truncated: bool = False


def _leaves(value: Any, path: str, budget: list[int],
            depth: int = 0) -> Iterator[tuple[str, Field]]:
    budget[0] -= 1
    if budget[0] < 0 or depth > 8 or len(path) > 240:
        return
    if isinstance(value, Mapping):
        for key, child in islice(value.items(), _FIELD_LIMIT):
            if budget[0] <= 0:
                break
            segment = str(key).replace("~", "~0").replace("/", "~1")
            yield from _leaves(child, path + "/" + segment, budget, depth + 1)
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value[:_FIELD_LIMIT]):
            if budget[0] <= 0:
                break
            yield from _leaves(child, f"{path}/{index}", budget, depth + 1)
    elif isinstance(value, str) and value.strip():
        yield path, Field(value[:4096], len(value) > 4096)
    elif type(value) in (int, float, bool):
        try:
            if len(_json(value)) <= 80:
                yield path, Field(value)
        except (ValueError, OverflowError):
            pass


def export(goal: str, sources: Mapping[str, Any], max_chars: int
           ) -> tuple[str, dict[tuple[str, str], Field]]:
    """Return prompt and the exact visible fields, not the original receipts."""
    fields: dict[tuple[str, str], Field] = {}
    base = _json({"goal": goal, "evidence": []})
    room = max_chars - len(base)
    per_source = room // max(1, len(sources))
    entries = []
    for source_id, node in sources.items():
        slots: list[dict[str, Any]] = []
        row = {"id": source_id, "fields": slots}
        remaining = per_source - len(_json(row)) - 1
        payload = {"output": node.result,
                   "observations": [item.as_dict() for item in node.evidence]}
        candidates = list(islice(_leaves(payload, "", [256]), _FIELD_LIMIT))
        # One long body must not crowd out short fields in the same receipt.
        candidates.sort(key=lambda item: (isinstance(item[1].value, str),
                                          len(item[1].value) if isinstance(item[1].value, str) else 0))
        for path, field in candidates:
            if remaining < 48:
                break
            value = {"path": path, "value": field.value, "truncated": field.truncated}
            size = len(_json(value)) + 1
            if size > remaining and isinstance(field.value, str):
                limit = min(len(field.value) - 1, max(0, remaining - 80 - len(path)))
                while limit > 0:
                    value = {"path": path, "value": field.value[:limit], "truncated": True}
                    size = len(_json(value)) + 1
                    if size <= remaining:
                        break
                    limit //= 2
                if not limit or not str(value["value"]).strip():
                    continue
            if size > remaining:
                continue
            slots.append(value)
            fields[source_id, path] = Field(value["value"], value["truncated"])
            remaining -= size
        if slots:
            entries.append(row)
    content = _json({"goal": goal, "evidence": entries})
    return (content, fields) if len(content) <= max_chars else ("", {})


class InvalidClaim(ValueError):
    pass


def _ref(value: Any, fields: Mapping[tuple[str, str], Field]) -> tuple[str, str]:
    if not isinstance(value, dict):
        raise InvalidClaim("invalid reference")
    source, path = value.get("source"), value.get("path")
    if not isinstance(source, str) or not isinstance(path, str) or (source, path) not in fields:
        raise InvalidClaim("reference was not included in the model context")
    return source, path


def _number(value: Any) -> Decimal:
    if type(value) is str:
        if not _NUMBER.fullmatch(value):
            raise InvalidClaim("expected a bounded decimal number")
        return Decimal(value)
    if type(value) not in (int, float, Decimal):
        raise InvalidClaim("expected a bounded decimal number")
    if type(value) is int and abs(value) >= 10 ** 24:
        raise InvalidClaim("expected a bounded decimal number")
    number = value if type(value) is Decimal else Decimal(str(value))
    if not number.is_finite() or number.adjusted() > 23:
        raise InvalidClaim("expected a bounded decimal number")
    if not number:
        return Decimal(0)
    _, digits, exponent = number.as_tuple()
    trailing = len(digits) - len("".join(map(str, digits)).rstrip("0"))
    if exponent + trailing < -12:
        raise InvalidClaim("expected a bounded decimal number")
    return number


def _render_number(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def verify(claims: Any, fields: Mapping[tuple[str, str], Field]
           ) -> tuple[list[str], list[str], list[dict[str, Any]]]:
    if not isinstance(claims, list) or len(claims) > _CLAIM_LIMIT:
        raise InvalidClaim("invalid claims list")
    lines, source_ids, records = [], [], []
    for claim in claims:
        if not isinstance(claim, dict):
            raise InvalidClaim("invalid claim")
        kind = claim.get("kind")
        if kind == "quote":
            ref = _ref(claim, fields)
            text = claim.get("quote")
            field = fields[ref]
            if (not isinstance(field.value, str) or not isinstance(text, str)
                    or not text.strip() or len(text) > 1200 or text not in field.value):
                raise InvalidClaim("quote does not match the exposed evidence")
            line = f"原文摘录：{text}"
            refs = [ref]
        elif kind == "number":
            ref = _ref(claim, fields)
            field = fields[ref]
            if field.truncated or _number(claim.get("value")) != _number(field.value):
                raise InvalidClaim("number does not match the exposed evidence")
            line = f"数值：{_render_number(_number(field.value))}"
            refs = [ref]
        elif kind == "sum":
            parts = claim.get("terms")
            if not isinstance(parts, list) or not 2 <= len(parts) <= 16:
                raise InvalidClaim("sum needs two to sixteen inputs")
            refs = [_ref(part, fields) for part in parts]
            if len(set(refs)) != len(refs) or any(fields[ref].truncated for ref in refs):
                raise InvalidClaim("sum repeats an input or uses a truncated field")
            with localcontext() as ctx:
                ctx.prec = 40  # 24 integer digits, 12 fractional, up to 16 terms.
                total = sum((_number(fields[ref].value) for ref in refs), Decimal())
            if _number(claim.get("value")) != total:
                raise InvalidClaim("sum does not match the exposed evidence")
            line = f"合计：{_render_number(total)}"
        else:
            raise InvalidClaim("unsupported claim type")
        lines.append(line)
        source_ids.extend(source for source, _ in refs if source not in source_ids)
        records.append({"kind": kind, "inputs": [{"source": source, "path": path}
                                                  for source, path in refs]})
    return lines, source_ids, records
