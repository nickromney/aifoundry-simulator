from h import *
import time, json
from jsonschema import Draft202012Validator as V
from app.tools import check_schema, schema_instance, strict_by_default, decide_tool_call, FunctionTool


def closed(props, **kw):
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False, **kw}


def judge(name, schema):
    try:
        check_schema(schema, strict=True)
        acc = "strict-accepted"
    except Exception as e:
        acc = f"refused: {e}"
    v = schema_instance(schema)
    errs = [e.message for e in V(schema).iter_errors(v)]
    print(f"[{name}] {acc}\n   schema={json.dumps(schema)}\n   instance={json.dumps(v)}\n   errors={errs}")


judge(
    "ref chain",
    closed({"a": {"$ref": "#/$defs/b"}}, **{"$defs": {"b": {"$ref": "#/$defs/c"}, "c": {"type": "string"}}}),
)
judge("ref escaped ~1", closed({"s": {"$ref": "#/$defs/a~1b"}}, **{"$defs": {"a/b": {"type": "string"}}}))
judge("ref into list", closed({"p": {"$ref": "#/properties/u/anyOf/0"}, "u": {"anyOf": [{"type": "string"}]}}))
judge("ref #", closed({"next": {"anyOf": [{"type": "null"}, {"$ref": "#"}]}, "me": {"$ref": "#"}}))
judge(
    "recursive via $defs",
    closed(
        {"n": {"$ref": "#/$defs/node"}},
        **{"$defs": {"node": closed({"next": {"anyOf": [{"$ref": "#/$defs/node"}, {"type": "null"}]}})}},
    ),
)
judge(
    "required not in properties",
    {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a", "b"], "additionalProperties": False},
)
judge("type list null first w/ enum-less", closed({"a": {"type": ["integer", "null"], "minimum": 3}}))
judge("maxLength<format", closed({"a": {"type": "string", "format": "uuid", "maxLength": 3}}))
judge("int multipleOf .5 excl", closed({"a": {"type": "integer", "exclusiveMinimum": 0.5, "multipleOf": 1.5}}))
judge("number big", closed({"a": {"type": "number", "minimum": 1e308, "multipleOf": 0.3}}))
judge("number tiny step", closed({"a": {"type": "number", "minimum": 0.1, "multipleOf": 1e-320}}))
judge("number 0.1 step", closed({"a": {"type": "number", "minimum": 0.25, "multipleOf": 0.1}}))
judge("max only", closed({"a": {"type": "number", "exclusiveMaximum": -0.5, "multipleOf": 0.2}}))
judge("depth 9 objects", (lambda f: f(f, 9))(lambda f, n: closed({"a": f(f, n - 1)}) if n else {"type": "string"}))
