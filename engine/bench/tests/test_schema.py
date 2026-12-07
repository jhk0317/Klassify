import copy
import json
import os
import unittest

from bench import schema
from bench.tests.v4ref import V4_DATA, v4runtime


def _tools():
    with open(os.path.join(V4_DATA, "tools_v4.0.json"), encoding="utf-8") as f:
        return json.load(f)


def _sample(s):
    """A value that satisfies a v4 tool parameter schema (first anyOf branch, required keys only)."""
    if "anyOf" in s:
        return _sample(s["anyOf"][0])
    t = s.get("type")
    t = t[0] if isinstance(t, list) else t
    if "enum" in s:
        return s["enum"][0]
    if t == "object":
        return {k: _sample(s["properties"][k]) for k in s.get("required", [])}
    return {"string": "x", "integer": 1, "number": 1.5, "boolean": True, "array": [], "null": None}.get(t, "x")


def _mutations(params):
    base = _sample(params)
    out = [base, None, [], "str", 3, {}]
    for k in params.get("required", []):
        m = copy.deepcopy(base)
        m.pop(k)
        out.append(m)
    for k, p in params.get("properties", {}).items():
        for bad in (None, 7, "s", [], {}, True):
            m = copy.deepcopy(base)
            m[k] = bad
            out.append(m)
    m = copy.deepcopy(base)
    m["unexpected_extra"] = 1
    out.append(m)
    return out


class ValidTest(unittest.TestCase):
    def test_valid_matches_v4(self):
        for t in _tools():
            for value in _mutations(t["parameters"]):
                with self.subTest(tool=t["name"], value=value):
                    self.assertEqual(schema.valid(value, t["parameters"]), v4runtime.valid(value, t["parameters"]))

    def test_valid_matches_v4_on_returns(self):
        envelope = {"ok": False, "data": None, "error": {"code": "NOT_FOUND", "message": "m"}}
        for t in _tools():
            self.assertEqual(schema.valid(envelope, t["returns"]), v4runtime.valid(envelope, t["returns"]))


class CheckSchemaTest(unittest.TestCase):
    def test_check_schema_rejects_unknown_keyword(self):
        errors = schema.check_schema({"type": "string", "minLength": 1})
        self.assertEqual(len(errors), 1)
        self.assertIn("minLength", errors[0])

    def test_check_schema_rejects_required_not_in_properties(self):
        errors = schema.check_schema({"type": "object", "properties": {"a": {"type": "string"}}, "required": ["b"]})
        self.assertTrue(any("'b'" in e for e in errors), errors)

    def test_check_schema_rejects_bad_keyword_values(self):
        self.assertTrue(schema.check_schema({"type": "strng"}))
        self.assertTrue(schema.check_schema({"enum": "a"}))
        self.assertTrue(schema.check_schema({"anyOf": {"type": "string"}}))
        self.assertTrue(schema.check_schema({"properties": {"a": 1}}))

    def test_check_schema_nested_errors_have_paths(self):
        errors = schema.check_schema({"type": "object", "properties": {"a": {"type": "array", "items": {"pattern": "x"}}}})
        self.assertEqual(len(errors), 1)
        self.assertIn("properties.a.items", errors[0])

    def test_check_schema_root_object(self):
        self.assertTrue(schema.check_schema({"type": "string"}, root_object=True))
        self.assertTrue(schema.check_schema({"type": "object", "properties": {}}, root_object=True))
        self.assertEqual(schema.check_schema({"type": "object", "properties": {}, "additionalProperties": False}, root_object=True), [])

    def test_all_v4_tool_schemas_pass(self):
        for t in _tools():
            with self.subTest(tool=t["name"]):
                self.assertEqual(schema.check_schema(t["parameters"], root_object=True), [])
                self.assertEqual(schema.check_schema(t["returns"]), [])


if __name__ == "__main__":
    unittest.main()
