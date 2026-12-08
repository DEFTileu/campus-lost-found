"""Validation for the structured-output schema vocabulary used by the model clients."""

import re
from datetime import date
from math import isfinite

_TYPES = {
    "object": lambda value: isinstance(value, dict),
    "array": lambda value: isinstance(value, list),
    "string": lambda value: isinstance(value, str),
    "null": lambda value: value is None,
    "boolean": lambda value: type(value) is bool,
    "integer": lambda value: type(value) is int or (
        type(value) is float and value.is_integer()
    ),
    "number": lambda value: type(value) is int or (
        type(value) is float and isfinite(value)
    ),
}
_KEYWORDS = {
    "$schema", "$id", "$defs", "definitions", "$ref", "type", "title", "description",
    "default", "examples", "required", "properties", "additionalProperties", "enum",
    "const", "items", "minLength", "maxLength", "pattern", "format", "minItems", "maxItems",
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
    "minProperties", "maxProperties", "anyOf", "oneOf", "allOf", "not",
}


def _equal(left, right) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_equal(a, b) for a, b in zip(left, right))
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_equal(left[k], right[k]) for k in left)
    return left == right


def matches_schema(value, schema: dict | bool, root: dict) -> bool:
    if isinstance(schema, bool):
        return schema
    if schema.keys() - _KEYWORDS:
        raise ValueError("Unsupported structured-output schema keyword")
    if "$ref" in schema:
        ref = schema["$ref"]
        if not ref.startswith("#/"):
            raise ValueError("Only local JSON Schema references are supported")
        target = root
        for part in ref[2:].split("/"):
            target = target[part.replace("~1", "/").replace("~0", "~")]
        if not matches_schema(value, target, root):
            return False
    if "type" in schema:
        types = schema["type"]
        if not any(_TYPES[kind](value) for kind in ([types] if isinstance(types, str) else types)):
            return False
    if "enum" in schema and not any(_equal(value, option) for option in schema["enum"]):
        return False
    if "const" in schema and not _equal(value, schema["const"]):
        return False
    for key, predicate in (
        ("anyOf", any), ("allOf", all), ("oneOf", lambda results: sum(results) == 1),
    ):
        if key in schema and not predicate(
            [matches_schema(value, child, root) for child in schema[key]]
        ):
            return False
    if "not" in schema and matches_schema(value, schema["not"], root):
        return False
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        additional = schema.get("additionalProperties", True)
        return (
            set(schema.get("required", ())) <= value.keys()
            and schema.get("minProperties", 0) <= len(value) <= schema.get("maxProperties", len(value))
            and all(matches_schema(item, properties.get(key, additional), root)
                    for key, item in value.items())
        )
    if isinstance(value, list):
        return (
            schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", len(value))
            and all(matches_schema(item, schema.get("items", True), root) for item in value)
        )
    if isinstance(value, str):
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", len(value)):
            return False
        if "pattern" in schema and not re.search(schema["pattern"], value):
            return False
        if schema.get("format") == "date":
            try:
                return date.fromisoformat(value).isoformat() == value
            except ValueError:
                return False
    if _TYPES["number"](value):
        if "multipleOf" in schema:
            from decimal import Decimal

            if Decimal(str(value)) % Decimal(str(schema["multipleOf"])):
                return False
        return (
            schema.get("minimum", value) <= value <= schema.get("maximum", value)
            and schema.get("exclusiveMinimum", float("-inf"))
            < value < schema.get("exclusiveMaximum", float("inf"))
        )
    return not (type(value) is float and not isfinite(value))
