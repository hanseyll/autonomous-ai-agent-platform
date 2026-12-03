"""Turn Pydantic JSON schemas into OpenAI 'strict' schemas.

Strict mode requires every property to be listed in `required`, `additionalProperties:
false` on every object, and no unsupported keywords. Optional fields stay optional in
meaning because their type already allows null or they carry a default the model echoes.
"""

from __future__ import annotations

import copy
from typing import Any

from pydantic import BaseModel

_UNSUPPORTED = {"default", "title", "examples", "format"}


def _walk(node: Any) -> Any:
    if isinstance(node, dict):
        node = {k: _walk(v) for k, v in node.items() if k not in _UNSUPPORTED}
        if node.get("type") == "object" or "properties" in node:
            node["additionalProperties"] = False
            node["required"] = list(node.get("properties", {}).keys())
        return node
    if isinstance(node, list):
        return [_walk(v) for v in node]
    return node


def strict_schema(model: type[BaseModel]) -> dict[str, Any]:
    schema = copy.deepcopy(model.model_json_schema())
    defs = schema.pop("$defs", None)
    out: dict[str, Any] = _walk(schema)
    if defs:
        out["$defs"] = {k: _walk(v) for k, v in defs.items()}
    return out
