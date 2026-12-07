"""The JSON Schema subset Bench understands, and nothing else.

`valid` is the v4 runtime validator unchanged. `check_schema` accepts exactly the keywords
`valid` interprets, so a schema that passes the tool typecheck means the same thing at run time.
"""
from __future__ import annotations

SUPPORTED_KEYWORDS = ("type", "properties", "required", "additionalProperties", "items",
                      "enum", "anyOf", "oneOf", "not", "description")
TYPES = ("object", "array", "string", "boolean", "integer", "number", "null")


def valid(value, s):
    if "anyOf" in s and not any(valid(value, x) for x in s["anyOf"]):
        return False
    if "oneOf" in s and sum(valid(value, x) for x in s["oneOf"]) != 1:
        return False
    if "not" in s and valid(value, s["not"]):
        return False
    types = s.get("type")
    types = types if isinstance(types, list) else [types]
    checks = {None: lambda: True, "object": lambda: isinstance(value, dict), "array": lambda: isinstance(value, list),
              "string": lambda: isinstance(value, str), "boolean": lambda: type(value) is bool,
              "integer": lambda: type(value) is int, "number": lambda: type(value) in (int, float),
              "null": lambda: value is None}
    if not any(checks[t]() for t in types):
        return False
    if "enum" in s and value not in s["enum"]:
        return False
    if isinstance(value, dict):
        if any(k not in value for k in s.get("required", [])):
            return False
        props = s.get("properties", {})
        extra = s.get("additionalProperties", True)
        if extra is False and any(k not in props for k in value):
            return False
        if any(not valid(v, props[k]) for k, v in value.items() if k in props):
            return False
        if isinstance(extra, dict) and any(not valid(v, extra) for k, v in value.items() if k not in props):
            return False
    if isinstance(value, list) and "items" in s and any(not valid(v, s["items"]) for v in value):
        return False
    return True


def first_error(value, s, path="$"):
    """A readable reason why `valid(value, s)` is False (None when it is valid)."""
    if "anyOf" in s and not any(valid(value, x) for x in s["anyOf"]):
        return f"{path}: matches none of the allowed shapes"
    if "oneOf" in s and sum(valid(value, x) for x in s["oneOf"]) != 1:
        return f"{path}: must match exactly one allowed shape"
    if "not" in s and valid(value, s["not"]):
        return f"{path}: matches a forbidden shape"
    if not valid(value, {k: v for k, v in s.items() if k in ("type",)}):
        return f"{path}: expected {s.get('type')}, got {type(value).__name__}"
    if "enum" in s and value not in s["enum"]:
        return f"{path}: {value!r} is not one of {s['enum']}"
    if isinstance(value, dict):
        for k in s.get("required", []):
            if k not in value:
                return f"{path}: missing '{k}'"
        props = s.get("properties", {})
        extra = s.get("additionalProperties", True)
        for k, v in value.items():
            if k in props:
                why = first_error(v, props[k], f"{path}.{k}")
                if why:
                    return why
            elif extra is False:
                return f"{path}: unexpected key '{k}'"
            elif isinstance(extra, dict):
                why = first_error(v, extra, f"{path}.{k}")
                if why:
                    return why
    if isinstance(value, list) and "items" in s:
        for i, v in enumerate(value):
            why = first_error(v, s["items"], f"{path}[{i}]")
            if why:
                return why
    return None


def _check(s, path, errors):
    where = path or "<root>"
    if not isinstance(s, dict):
        errors.append(f"{where}: schema must be an object")
        return
    for key, value in s.items():
        if key not in SUPPORTED_KEYWORDS:
            errors.append(f"{where}: unsupported keyword '{key}'")
            continue
        if key == "type":
            names = value if isinstance(value, list) else [value]
            if not names or any(n not in TYPES for n in names):
                errors.append(f"{where}: invalid type {value!r}")
        elif key == "properties":
            if not isinstance(value, dict):
                errors.append(f"{where}: properties must be an object")
            else:
                for name, sub in value.items():
                    _check(sub, f"{path}.properties.{name}".lstrip("."), errors)
        elif key == "required":
            if not isinstance(value, list) or any(not isinstance(k, str) for k in value):
                errors.append(f"{where}: required must be a list of strings")
            elif isinstance(s.get("properties"), dict):
                # A bare `required` (no sibling properties) is the conditional idiom used inside
                # oneOf/not branches; it names keys declared by the parent schema.
                for k in value:
                    if k not in s["properties"]:
                        errors.append(f"{where}: required key '{k}' is not in properties")
        elif key == "additionalProperties":
            if isinstance(value, dict):
                _check(value, f"{path}.additionalProperties".lstrip("."), errors)
            elif not isinstance(value, bool):
                errors.append(f"{where}: additionalProperties must be a boolean or a schema")
        elif key in ("items", "not"):
            _check(value, f"{path}.{key}".lstrip("."), errors)
        elif key == "enum":
            if not isinstance(value, list) or not value:
                errors.append(f"{where}: enum must be a non-empty list")
        elif key in ("anyOf", "oneOf"):
            if not isinstance(value, list) or not value:
                errors.append(f"{where}: {key} must be a non-empty list")
            else:
                for i, sub in enumerate(value):
                    _check(sub, f"{path}.{key}[{i}]".lstrip("."), errors)
        elif key == "description" and not isinstance(value, str):
            errors.append(f"{where}: description must be a string")


def check_schema(s, *, root_object=False):
    """Error strings for anything `valid` would not interpret as written. Empty list means OK."""
    errors = []
    _check(s, "", errors)
    if root_object and isinstance(s, dict):
        if s.get("type") != "object":
            errors.append("<root>: input schema must have type 'object'")
        if s.get("additionalProperties") is not False:
            errors.append("<root>: input schema must set additionalProperties to false")
    return errors
