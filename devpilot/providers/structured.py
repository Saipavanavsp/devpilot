"""Typed model output: a Pydantic model in, a validated instance out."""

import json
from typing import Any

from pydantic import BaseModel, ValidationError

from devpilot.providers.base import Provider, ProviderError

# Validation keywords that some structured-output APIs reject. Pydantic still enforces them.
UNSUPPORTED = {
    "title", "default", "minLength", "maxLength", "minimum", "maximum", "exclusiveMinimum",
    "exclusiveMaximum", "minItems", "maxItems", "pattern", "examples",
}  # fmt: skip


class StructuredOutputError(ProviderError):
    pass


def strict_schema(model: type[BaseModel]) -> dict[str, Any]:
    """The model's JSON schema with references inlined, every field required and no extras."""
    root = model.model_json_schema()
    definitions = root.pop("$defs", {})

    def convert(node: Any, is_property_map: bool = False) -> Any:
        if isinstance(node, list):
            return [convert(item) for item in node]
        if not isinstance(node, dict):
            return node
        if is_property_map:
            return {name: convert(value) for name, value in node.items()}
        if "$ref" in node:
            return convert(definitions[node["$ref"].rsplit("/", 1)[-1]])
        result = {
            key: convert(value, is_property_map=key == "properties")
            for key, value in node.items()
            if key not in UNSUPPORTED
        }
        if result.get("type") == "object" and "properties" in result:
            result["required"] = list(result["properties"])
            result["additionalProperties"] = False
        return result

    return convert(root)


def _extract_json(text: str) -> Any:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
    return json.loads(text)


def ask[Model: BaseModel](
    provider: Provider, system: str, prompt: str, output: type[Model], *, attempts: int = 2
) -> Model:
    """Ask for JSON and validate it, sending the validation error back once if it is wrong."""
    schema = strict_schema(output)
    request = prompt
    problem = ""
    for _ in range(attempts):
        text, _usage = provider.complete_json(system, request, schema)
        try:
            return output.model_validate(_extract_json(text))
        except (json.JSONDecodeError, ValidationError) as exc:
            problem = str(exc)[:800]
            request = (
                f"{prompt}\n\nYour previous answer was rejected: {problem}\n"
                "Answer again with valid JSON that matches the schema. Keep every list short."
            )
    raise StructuredOutputError(f"The model did not return a valid {output.__name__}: {problem}")
