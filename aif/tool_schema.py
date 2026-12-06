"""Small JSON-Schema subset used to validate tool arguments before dispatch."""
from __future__ import annotations

import re
from typing import Any, Mapping


def validate_tool_arguments(schema: Mapping[str, Any] | None,
                            arguments: Mapping[str, Any] | None) -> list[str]:
    schema = schema if isinstance(schema, Mapping) else {}
    arguments = arguments if isinstance(arguments, Mapping) else {}
    errors: list[str] = []
    required = [str(item) for item in schema.get("required") or ()]
    for key in required:
        if key not in arguments:
            errors.append(f"missing tool arguments: {key}")
    properties = schema.get("properties")
    properties = properties if isinstance(properties, Mapping) else {}
    if schema.get("additionalProperties") is False:
        for key in sorted(set(arguments) - set(properties)):
            errors.append(f"unknown tool arguments: {key}")
    for key, value in arguments.items():
        rule = properties.get(key)
        if isinstance(rule, Mapping):
            errors.extend(_validate(rule, value, key))
    return errors


def _validate(rule: Mapping[str, Any], value: Any, path: str) -> list[str]:
    expected = rule.get("type")
    if isinstance(expected, list):
        allowed = expected
    elif expected:
        allowed = [expected]
    else:
        allowed = []
    if allowed and not any(_matches_type(name, value) for name in allowed):
        return [f"{path} has wrong type"]
    errors: list[str] = []
    if "enum" in rule and value not in list(rule.get("enum") or ()):
        errors.append(f"{path} is not one of the allowed values")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in rule and value < rule["minimum"]:
            errors.append(f"{path} is below minimum")
        if "maximum" in rule and value > rule["maximum"]:
            errors.append(f"{path} is above maximum")
    if isinstance(value, str):
        if "minLength" in rule and len(value) < int(rule["minLength"]):
            errors.append(f"{path} is too short")
        if "maxLength" in rule and len(value) > int(rule["maxLength"]):
            errors.append(f"{path} is too long")
        pattern = rule.get("pattern")
        if isinstance(pattern, str):
            try:
                if re.search(pattern, value) is None:
                    errors.append(f"{path} does not match pattern")
            except re.error:
                pass
    if isinstance(value, list):
        minimum = rule.get("minItems")
        maximum = rule.get("maxItems")
        if minimum is not None and len(value) < int(minimum):
            errors.append(f"{path} has too few items")
        if maximum is not None and len(value) > int(maximum):
            errors.append(f"{path} has too many items")
        item_rule = rule.get("items")
        if isinstance(item_rule, Mapping):
            for index, item in enumerate(value):
                errors.extend(_validate(item_rule, item, f"{path}[{index}]"))
    if isinstance(value, Mapping) and isinstance(rule.get("properties"), Mapping):
        errors.extend(validate_tool_arguments(rule, value))
    return errors


def _matches_type(name: str, value: Any) -> bool:
    if name == "string":
        return isinstance(value, str)
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if name == "boolean":
        return isinstance(value, bool)
    if name == "object":
        return isinstance(value, Mapping)
    if name == "array":
        return isinstance(value, list)
    if name == "null":
        return value is None
    return True
