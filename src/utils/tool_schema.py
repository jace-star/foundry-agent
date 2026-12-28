"""把工具的输入输出字段说明整理成提示词。"""

from __future__ import annotations

from typing import Any

from langchain_core.tools import BaseTool


def describe_tool(tool: BaseTool) -> str:
    """工具名、说明，以及能读到的输入输出字段注释。"""
    description = getattr(tool, "description", "") or ""
    lines = [f"- {tool.name}: {description}".rstrip()]
    lines.extend(_schema_lines("输入", _input_schema(tool)))
    lines.extend(_schema_lines("返回", _output_schema(tool)))
    return "\n".join(lines)


def _input_schema(tool: BaseTool) -> dict[str, Any] | None:
    metadata = getattr(tool, "metadata", None) or {}
    if isinstance(metadata.get("input_schema"), dict):
        return metadata["input_schema"]
    schema = getattr(tool, "args_schema", None)
    if isinstance(schema, dict):
        return schema
    if schema is not None and hasattr(schema, "model_json_schema"):
        produced = schema.model_json_schema()
        if isinstance(produced, dict):
            return produced
    return None


def _output_schema(tool: BaseTool) -> dict[str, Any] | None:
    metadata = getattr(tool, "metadata", None) or {}
    schema = metadata.get("output_schema")
    if isinstance(schema, dict):
        return schema
    return None


def _schema_lines(label: str, schema: dict[str, Any] | None) -> list[str]:
    if not schema:
        return []
    properties = schema.get("properties")
    if not isinstance(properties, dict) or not properties:
        note = schema.get("description")
        if isinstance(note, str) and note.strip():
            return [f"  {label}: {note.strip()}"]
        return []
    required = set(schema.get("required") or [])
    lines = [f"  {label}:"]
    for name, prop in properties.items():
        if not isinstance(prop, dict):
            continue
        lines.append(f"  - {name} ({_type_name(prop)}, {'必填' if name in required else '可选'}){_note(prop)}")
    return lines


def _note(prop: dict[str, Any]) -> str:
    parts: list[str] = []
    description = prop.get("description")
    if isinstance(description, str) and description.strip():
        parts.append(description.strip())
    enum = prop.get("enum")
    if isinstance(enum, list) and enum:
        shown = ", ".join(str(item) for item in enum[:8])
        parts.append(f"可选值: {shown}")
    nested = prop.get("properties")
    if isinstance(nested, dict):
        children = [
            f"{name}: {note}"
            for name, child in nested.items()
            if isinstance(child, dict)
            and (note := (child.get("description") or child.get("title") or ""))
        ]
        if children:
            parts.append("; ".join(children))
    if not parts and isinstance(prop.get("items"), dict):
        item_note = prop["items"].get("description")
        if isinstance(item_note, str) and item_note.strip():
            parts.append(item_note.strip())
    if not parts:
        return ""
    return ": " + "。".join(parts)


def _type_name(prop: dict[str, Any]) -> str:
    raw = prop.get("type") or "object"
    if isinstance(raw, list):
        return " | ".join(str(item) for item in raw)
    return str(raw)
