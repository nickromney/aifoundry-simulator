"""Microsoft's published OpenAPI documents, read as JSON Schema and used to judge a reply.

The vendored files (contracts/azure/specs) are OpenAPI 2.0, 3.0 and 3.2. Each
becomes a JSON Schema 2020-12 document, so one library judges them all:

- ``nullable`` and ``x-nullable`` become a ``null`` type;
- a boolean ``exclusiveMinimum`` becomes the number it qualifies;
- an enum marked ``x-ms-enum.modelAsString`` is opened, which is what the mark means;
- a ``discriminator`` picks the subtype whose fields the value must have;
- in a request, a ``readOnly`` property is not required.

A finding is one line of text naming the place and the problem, with array
positions written ``*`` so that it stays the same whatever a reply holds.
"""

from __future__ import annotations

import copy
import functools
import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

AZURE = Path(__file__).resolve().parents[2] / "contracts" / "azure"
METHODS = ("get", "put", "post", "patch", "delete")
Schema = dict[str, Any]

# Keywords whose value is a schema, a list of schemas or a map of names to schemas. Nothing else is descended into.
_ONE = ("items", "additionalProperties", "not", "contentSchema", "itemSchema", "schema")
_MANY = ("allOf", "anyOf", "oneOf")
_NAMED = ("properties", "patternProperties")
# Our own keyword, on a base whose subtypes a field picks: the field, and the values that pick one.
SUBTYPES = "x-subtypes"
# Words about a schema that say nothing about a value, or that mean something else in JSON Schema.
_DROPPED = {"discriminator", "example", "examples", "default", "nullable", "x-nullable", "readOnly", "xml", "$id"}


@dataclass(frozen=True)
class Operation:
    contract: str
    method: str
    path: str
    id: str

    @property
    def pointer(self) -> str:
        """The operation's place in its document, as a JSON pointer."""
        return f"#/paths/{self.path.replace('~', '~0').replace('/', '~1')}/{self.method}"


class Contract:
    """One vendored document."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.document: Schema = json.loads((AZURE / "specs" / f"{name}.json").read_text(encoding="utf-8"))
        self.swagger = "swagger" in self.document
        self.operations = {
            f"{method.upper()} {path}": Operation(name, method, path, item[method].get("operationId", ""))
            for path, item in self.document["paths"].items()
            for method in METHODS
            if method in item
        }

    # --- What the document says about an operation

    def raw(self, operation: Operation) -> Schema:
        return self.document["paths"][operation.path][operation.method]

    def resolve(self, node: Schema) -> Schema:
        while "$ref" in node:
            found: Any = self.document
            for part in node["$ref"].removeprefix("#/").split("/"):
                found = found[part.replace("~1", "/").replace("~0", "~")]
            node = found
        return node

    def parameters(self, operation: Operation, where: str) -> list[Schema]:
        shared = self.document["paths"][operation.path].get("parameters", [])
        found = [self.resolve(raw) for raw in [*shared, *self.raw(operation).get("parameters", [])]]
        return [parameter for parameter in found if parameter["in"] == where]

    def request(self, operation: Operation) -> Schema | None:
        """The schema of a JSON request body."""
        if self.swagger:
            return next((parameter["schema"] for parameter in self.parameters(operation, "body")), None)
        body = self.raw(operation).get("requestBody")
        return self.resolve(body)["content"].get("application/json", {}).get("schema") if body else None

    def success(self, operation: Operation) -> dict[int, Schema]:
        """Every documented 2xx."""
        responses = self.raw(operation)["responses"]
        return {int(code): self.resolve(found) for code, found in responses.items() if code.startswith("2")}

    def failure(self, operation: Operation) -> Schema | None:
        """The documented refusal, if the document has one."""
        responses = self.raw(operation)["responses"]
        found = responses.get("default") or responses.get("4XX")
        return self.resolve(found) if found else None

    def body(self, response: Schema, media: str = "application/json") -> Schema | None:
        """The schema of a documented response, if it has a body."""
        if self.swagger:
            return response.get("schema")
        content = response.get("content", {}).get(media, {})
        return content.get("schema") or content.get("itemSchema")

    # --- Judging a value

    @functools.cached_property
    def _judges(self) -> dict[bool, _Judge]:
        return {sent: _Judge(self.document, sent=sent) for sent in (False, True)}

    def problems(self, schema: Schema, value: Any, *, sent: bool = False) -> list[str]:
        """What is wrong with ``value``. ``sent`` is set for a request, unset for a reply."""
        return self._judges[sent].problems(schema, value)

    def undocumented(self, schema: Schema, value: Any) -> list[str]:
        """The fields of a reply the schema does not name."""
        return self._judges[False].undocumented(schema, value)

    def properties(self, schema: Schema) -> dict[str, Schema]:
        """The fields a request body may have, whichever part of the schema names them."""
        node = self.resolve(schema)
        found: dict[str, Schema] = {}
        for keyword in _MANY:
            for part in node.get(keyword, []):
                found |= self.properties(part)
        return found | node.get("properties", {})

    def required(self, schema: Schema) -> list[str]:
        node = self.resolve(schema)
        found = list(node.get("required", []))
        for part in node.get("allOf", []):
            found += self.required(part)
        return list(dict.fromkeys(found))


@functools.cache
def contract(name: str) -> Contract:
    return Contract(name)


# --- OpenAPI to JSON Schema ------------------------------------------------


def _nullable(schema: Schema) -> Schema:
    if isinstance(schema.get("type"), str) and "$ref" not in schema:
        widened = {**schema, "type": [schema["type"], "null"]}
        return {**widened, "enum": [*schema["enum"], None]} if "enum" in schema else widened
    return {"anyOf": [schema, {"type": "null"}]}


def _bounds(schema: Schema) -> None:
    """OpenAPI 3.0 and 2.0 say ``exclusiveMinimum: true`` beside ``minimum``."""
    for exclusive, plain in (("exclusiveMinimum", "minimum"), ("exclusiveMaximum", "maximum")):
        flag = schema.get(exclusive)
        if isinstance(flag, bool):
            del schema[exclusive]
            if flag and plain in schema:
                schema[exclusive] = schema.pop(plain)


class _Converter:
    def __init__(self, document: Schema, *, sent: bool) -> None:
        self.sent = sent
        swagger = "swagger" in document
        self.root = "#/definitions/" if swagger else "#/components/schemas/"
        self.named: dict[str, Schema] = document["definitions"] if swagger else document["components"]["schemas"]
        self.subtypes = {name: found for name in self.named if (found := self._subtypes(name))}

    def _subtypes(self, name: str) -> dict[str, str]:
        """Discriminator value to the reference it selects, for a base its subtypes extend."""
        schema = self.named[name]
        if "discriminator" not in schema or any(keyword in schema for keyword in ("anyOf", "oneOf")):
            return {}
        if isinstance(schema["discriminator"], dict):
            return dict(schema["discriminator"].get("mapping", {}))
        here = self.root + name
        return {
            other.get("x-ms-discriminator-value", key): self.root + key
            for key, other in self.named.items()
            if any(part.get("$ref") == here for part in other.get("allOf", []))
        }

    def document(self) -> Schema:
        converted: Schema = {}
        for name, schema in self.named.items():
            plain = self.convert(schema, owner=name)
            if name not in self.subtypes:
                converted[name] = plain
                continue
            field = schema["discriminator"]
            field = field["propertyName"] if isinstance(field, dict) else field
            chosen = [
                {"if": {"properties": {field: {"const": value}}, "required": [field]}, "then": {"$ref": reference}}
                for value, reference in self.subtypes[name].items()
            ]
            converted[f"{name}.base"] = plain
            converted[name] = {
                "allOf": [{"$ref": f"{self.root}{name}.base"}, *chosen],
                SUBTYPES: {"field": field, "values": list(self.subtypes[name])},
            }
        tree: Schema = converted
        for part in reversed(self.root.strip("#/").split("/")):
            tree = {part: tree}
        return tree

    def _extends(self, part: Schema, owner: str | None) -> Schema:
        """An ``allOf`` entry, with the base a subtype extends taken as it stands and not as a choice of subtypes."""
        name = part.get("$ref", "").removeprefix(self.root)
        if owner is not None and self.root + owner in self.subtypes.get(name, {}).values():
            return {"$ref": f"{self.root}{name}.base"}
        return self.convert(part)

    def convert(self, schema: Any, owner: str | None = None) -> Any:
        if not isinstance(schema, dict):
            return schema  # additionalProperties: true
        made = {key: value for key, value in schema.items() if key not in _DROPPED and not key.startswith("x-")}
        for key in _ONE:
            if key in made:
                made[key] = self.convert(made[key])
        for key in _MANY:
            if key in made:
                made[key] = [self._extends(part, owner) if key == "allOf" else self.convert(part) for part in made[key]]
        for key in _NAMED:
            if key in made:
                made[key] = {name: self.convert(part) for name, part in made[key].items()}
        if self.sent and "required" in made:
            fixed = {name for name, part in schema.get("properties", {}).items() if part.get("readOnly")}
            made["required"] = [name for name in made["required"] if name not in fixed]
        if schema.get("x-ms-enum", {}).get("modelAsString"):
            made.pop("enum", None)
        _bounds(made)
        return _nullable(made) if schema.get("nullable") or schema.get("x-nullable") else made


# --- Findings --------------------------------------------------------------

BASE_URI = "urn:contract"


def _place(path: Any) -> str:
    return "/" + "/".join("*" if isinstance(part, int) else str(part) for part in path)


def _described(error: ValidationError) -> str:
    place = _place(error.absolute_path)
    if error.validator == "required":
        missing = next(
            name for name in error.validator_value if name not in error.instance and repr(name) in error.message
        )
        return f"{place}: missing '{missing}'"
    kinds = _kinds(error)
    if kinds:
        return f"{place}: {_kind(error.instance)} where the contract has {' or '.join(kinds)}"
    if error.validator in ("enum", "const"):
        return f"{place}: {json.dumps(error.instance)} is not a documented value"
    return f"{place}: breaks '{error.validator}'"


def _kinds(error: ValidationError) -> list[str]:
    """The types a value was to have, when having none of them is all that is wrong with it."""
    if error.validator == "type":
        wanted = error.validator_value
        return list(wanted) if isinstance(wanted, list) else [wanted]
    if not error.context or any(inner.path or not _kinds(inner) for inner in error.context):
        return []
    return list(dict.fromkeys(kind for inner in error.context for kind in _kinds(inner)))


def _kind(value: Any) -> str:
    kinds = {bool: "boolean", int: "integer", float: "number", str: "string", list: "array", dict: "object"}
    return kinds.get(type(value), "null")


def _leaves(error: ValidationError) -> list[ValidationError]:
    """The errors behind an ``anyOf`` or ``oneOf``: those of the branch that comes closest."""
    if not error.context or _kinds(error):
        return [error]
    branches: dict[Any, list[ValidationError]] = {}
    for inner in error.context:
        branches.setdefault(inner.schema_path[0], []).extend(_leaves(inner))
    return min(branches.values(), key=lambda found: _distance(found, len(error.absolute_path)))


def _distance(found: list[ValidationError], depth: int) -> tuple[int, int]:
    """How far a branch is from fitting. One for another kind of value altogether comes last."""
    other_kind = sum(
        (bool(_kinds(error)) and len(error.absolute_path) == depth)
        or (error.validator in ("const", "enum") and len(error.absolute_path) == depth + 1)
        for error in found
    )
    return other_kind, len(found)


class _Judge:
    def __init__(self, document: Schema, *, sent: bool) -> None:
        self.converter = _Converter(document, sent=sent)
        self.document = self.converter.document()
        resource = Resource.from_contents(self.document, default_specification=DRAFT202012)
        self.registry: Registry = Registry().with_resource(BASE_URI, resource)

    def _absolute(self, schema: Any) -> Any:
        """``schema`` with its references made absolute, so it can stand outside the document."""
        if isinstance(schema, list):
            return [self._absolute(part) for part in schema]
        if not isinstance(schema, dict):
            return schema
        return {
            key: BASE_URI + value if key == "$ref" and value.startswith("#") else self._absolute(value)
            for key, value in schema.items()
        }

    def _validator(self, schema: Schema) -> Any:
        return Draft202012Validator(schema, registry=self.registry, format_checker=Draft202012Validator.FORMAT_CHECKER)

    def _errors(self, schema: Schema, value: Any) -> list[ValidationError]:
        return [leaf for error in self._validator(schema).iter_errors(value) for leaf in _leaves(error)]

    def problems(self, schema: Schema, value: Any) -> list[str]:
        ready = self._absolute(self.converter.convert(copy.deepcopy(schema)))
        return sorted({_described(error) for error in self._errors(ready, value)})

    def undocumented(self, schema: Schema, value: Any) -> list[str]:
        ready = self._absolute(self.converter.convert(copy.deepcopy(schema)))
        return sorted(set(self._unnamed([ready], value, "")))

    def _applying(self, schema: Schema, value: Any) -> Iterator[Schema]:
        """Every part of ``schema`` that has something to say about ``value`` itself."""
        if "$ref" in schema:
            pointer = schema["$ref"].removeprefix(BASE_URI)
            yield from self._applying(self._absolute(_at(self.document, pointer)), value)
        yield schema
        for part in schema.get("allOf", []):
            yield from self._applying(part, value)
        if "if" in schema and self._validator(schema["if"]).is_valid(value):
            yield from self._applying(schema["then"], value)
        for keyword in ("anyOf", "oneOf"):
            if keyword in schema:
                counted = [(self._errors(part, value), part) for part in schema[keyword]]
                fitting = [part for errors, part in counted if not errors]
                closest = min(counted, key=lambda pair: _distance(pair[0], 0))[1]
                for part in fitting or [closest]:
                    yield from self._applying(part, value)

    def _unnamed(self, schemas: list[Schema], value: Any, place: str) -> Iterator[str]:
        if not isinstance(value, dict | list):
            return
        parts = [part for schema in schemas for part in self._applying(schema, value)]
        if isinstance(value, list):
            items = [part["items"] for part in parts if isinstance(part.get("items"), dict)]
            for member in value:
                yield from self._unnamed(items, member, f"{place}/*") if items else ()
            return
        unknown = _unknown_subtype(parts, value)
        if unknown:
            # Which fields it may have is not known either, so they are not named one by one.
            yield f"{place}/{unknown}: {json.dumps(value[unknown])} selects no documented subtype"
            return
        named = [part["properties"] for part in parts if "properties" in part]
        extra = [
            part["additionalProperties"] for part in parts if part.get("additionalProperties") not in (None, False)
        ]
        for name, member in value.items():
            described = [properties[name] for properties in named if name in properties]
            if described:
                yield from self._unnamed(described, member, f"{place}/{name}")
            elif named and not extra:
                yield f"{place or '/'}: undocumented field '{name}'"


def _unknown_subtype(parts: list[Schema], value: dict[str, Any]) -> str | None:
    """The field that should pick a subtype and holds a value that picks none."""
    choices = [part[SUBTYPES] for part in parts if SUBTYPES in part]
    return next((c["field"] for c in choices if c["field"] in value and value[c["field"]] not in c["values"]), None)


def _at(document: Schema, pointer: str) -> Schema:
    found: Any = document
    for part in pointer.removeprefix("#/").split("/"):
        found = found[part.replace("~1", "/").replace("~0", "~")]
    return found
