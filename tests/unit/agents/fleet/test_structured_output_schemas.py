"""Guard: every fleet structured-output schema stays within the API's limits.

AFX-203: after AFX-200 added one more list field, every nightly QA call
failed with `400 Schema is too complex`. The QA models had no `required`
fields, so every property counted as an optional parameter. This test
builds the JSON schema of every model the fleet passes to
`structured_call` / `structured_call_with_backoff` and checks it against
the documented limits, so the next schema edit fails here, not on staging.
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

import agentfx.agents.fleet as fleet_pkg

pytestmark = pytest.mark.unit

# Documented limits: "Schema complexity limits" -> "Explicit limits",
# https://platform.claude.com/docs/en/build-with-claude/structured-outputs
#   "Optional parameters | 24 | Total optional parameters across all strict
#    tool schemas and JSON output schemas. Each parameter not listed in
#    `required` counts toward this limit."
#   "Parameters with union types | 16 | Total parameters that use `anyOf`
#    or type arrays ... across all strict schemas."
# Beyond these the page says there are undocumented internal grammar-size
# limits that return "Schema is too complex for compilation".
API_MAX_OPTIONAL_PARAMS = 24
API_MAX_UNION_PARAMS = 16

# Project ceiling, below the documented one. The documented numbers are not
# the whole story (nested optional fields inside arrays compound), and on
# 2026-12-01 a schema with 18 optional parameters was rejected while PMBrief
# with 16 is accepted in production. 16 is the highest count known to work.
PROJECT_MAX_OPTIONAL_PARAMS = 16

# Same doc, "JSON Schema limitations" -> "Not supported".
UNSUPPORTED_KEYWORDS = frozenset(
    {
        "oneOf",
        "not",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minLength",
        "maxLength",
        "maxItems",
        "uniqueItems",
    }
)


def _schema_models() -> list[type[BaseModel]]:
    """Every class passed as `schema=` to a structured-call helper."""
    found: dict[str, type[BaseModel]] = {}
    for path in sorted(Path(next(iter(fleet_pkg.__path__))).glob("*.py")):
        tree = ast.parse(path.read_text())
        module = importlib.import_module(f"agentfx.agents.fleet.{path.stem}")
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = getattr(func, "attr", getattr(func, "id", ""))
            if name not in ("structured_call", "structured_call_with_backoff"):
                continue
            for kw in node.keywords:
                if kw.arg == "schema" and isinstance(kw.value, ast.Name):
                    model = getattr(module, kw.value.id, None)
                    if not (isinstance(model, type) and issubclass(model, BaseModel)):
                        continue  # a forwarded parameter, not a concrete model
                    found[f"{model.__module__}.{model.__name__}"] = model
    return list(found.values())


def _resolve(schema: dict[str, Any], node: Any) -> Any:
    if isinstance(node, dict) and "$ref" in node:
        return schema["$defs"][node["$ref"].rsplit("/", 1)[-1]]
    return node


def _measure(model: type[BaseModel]) -> dict[str, Any]:
    schema = model.model_json_schema()
    out: dict[str, Any] = {"optional": 0, "union": 0, "keywords": set()}

    def walk(node: Any) -> None:
        node = _resolve(schema, node)
        if isinstance(node, dict):
            out["keywords"] |= UNSUPPORTED_KEYWORDS & node.keys()
            if "properties" in node:
                required = set(node.get("required", []))
                for key, prop in node["properties"].items():
                    if key not in required:
                        out["optional"] += 1
                    prop_r = _resolve(schema, prop)
                    if "anyOf" in prop_r or isinstance(prop_r.get("type"), list):
                        out["union"] += 1
                    walk(prop)
            for key, value in node.items():
                if key not in ("properties", "$defs"):
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(schema)
    return out


def test_call_sites_are_discovered() -> None:
    names = {m.__name__ for m in _schema_models()}
    assert {
        "QADivergenceReport",
        "TechnicalHealthReport",
        "PMBrief",
        "Review",
    } <= names


@pytest.mark.parametrize("model", _schema_models(), ids=lambda m: m.__name__)
def test_schema_within_api_limits(model: type[BaseModel]) -> None:
    m = _measure(model)
    assert m["optional"] <= PROJECT_MAX_OPTIONAL_PARAMS <= API_MAX_OPTIONAL_PARAMS, (
        f"{model.__name__} has {m['optional']} optional parameters (fields not in "
        f"`required`); keep it at or below {PROJECT_MAX_OPTIONAL_PARAMS}. Make "
        "fields required instead (see _AllRequiredModel in quant_analyst.py)."
    )
    assert m["union"] <= API_MAX_UNION_PARAMS
    assert not m["keywords"], f"unsupported JSON Schema keywords: {m['keywords']}"


def test_qa_models_send_every_field_as_required() -> None:
    from agentfx.agents.fleet.quant_analyst import (
        QADivergenceReport,
        TechnicalHealthReport,
    )

    for model in (QADivergenceReport, TechnicalHealthReport):
        assert _measure(model)["optional"] == 0


def test_qa_models_still_validate_partial_output() -> None:
    from agentfx.agents.fleet.quant_analyst import QADivergenceReport

    report = QADivergenceReport.model_validate({"headline": "h"})
    assert report.work_orders == []


def test_guard_rejects_the_pre_fix_shape() -> None:
    """An all-optional model like QA's before AFX-203 trips the ceiling."""

    class Item(BaseModel):
        a: str = ""
        b: str = ""
        c: str = ""
        d: str = ""
        e: str = ""
        f: str = ""
        g: str = ""
        h: str = ""
        i: str = ""
        j: str = ""
        k: list[str] = []

    class Report(BaseModel):
        w: str = ""
        x: str = ""
        y: list[Item] = []
        z: list[Item] = []

    assert _measure(Report)["optional"] > PROJECT_MAX_OPTIONAL_PARAMS
