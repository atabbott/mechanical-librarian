"""Each lab's rendering of a reply schema (ADR-0109 s4).

Each lab accepts a different subset of JSON Schema, so an adapter sends the
product's schema with only the keywords its lab accepts. What each lab drops
is data here; the rendering is one pure function. Only the request carries
the rendering: the product's own admission still validates every reply
against the full schema, and a reply that fails it is unusable.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SchemaSubset:
    """The keywords a lab refuses: always dropped, plus `minItems` above
    `min_items_ceiling` when one is set."""

    dropped: frozenset[str]
    min_items_ceiling: int | None = None


# Anthropic refuses string-length and numeric bounds, and array bounds other
# than minItems 0 or 1.
ANTHROPIC_SCHEMA = SchemaSubset(
    frozenset(
        {
            "$schema",
            "minLength",
            "maxLength",
            "maxItems",
            "minimum",
            "maximum",
            "multipleOf",
        }
    ),
    min_items_ceiling=1,
)
OPENAI_SCHEMA = SchemaSubset(frozenset({"$schema", "minLength", "maxLength"}))
# Keywords whose value is one subschema, a list of them, or a map of names
# to them; every other keyword's value is data and is copied as it is.
_SUBSCHEMA = frozenset({"items", "additionalProperties", "not", "contains"})
_SUBSCHEMA_LISTS = frozenset({"anyOf", "oneOf", "allOf", "prefixItems"})
_SUBSCHEMA_MAPS = frozenset({"properties", "$defs", "patternProperties"})


def render_schema(schema: object, subset: SchemaSubset) -> object:
    """`schema` with each keyword `subset` refuses left out, at every level
    where a subschema stands, and nothing else changed."""
    if type(schema) is not dict:
        return schema
    rendered: dict[str, object] = {}
    for keyword, value in schema.items():
        if keyword in subset.dropped or (
            keyword == "minItems"
            and subset.min_items_ceiling is not None
            and not (type(value) is int and value <= subset.min_items_ceiling)
        ):
            continue
        if keyword in _SUBSCHEMA:
            rendered[keyword] = render_schema(value, subset)
        elif keyword in _SUBSCHEMA_LISTS and type(value) is list:
            rendered[keyword] = [render_schema(item, subset) for item in value]
        elif keyword in _SUBSCHEMA_MAPS and type(value) is dict:
            rendered[keyword] = {
                name: render_schema(item, subset) for name, item in value.items()
            }
        else:
            rendered[keyword] = value
    return rendered


__all__ = ["ANTHROPIC_SCHEMA", "OPENAI_SCHEMA", "SchemaSubset", "render_schema"]
