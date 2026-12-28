"""把 OpenAPI / Swagger 文档变成可调用工具，并保留字段说明。"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlparse

import httpx
from langchain_core.tools import StructuredTool

_METHODS = ("get", "post", "put", "patch", "delete")
_NAME_RE = re.compile(r"[^A-Za-z0-9_]+")


def is_openapi_connection(connection: Mapping[str, Any]) -> bool:
    return str(connection.get("transport") or "") == "openapi"


async def fetch_openapi_spec(
    endpoint: str,
    headers: Mapping[str, str] | None = None,
    *,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """拉取 OpenAPI 或 Swagger JSON。"""
    _check_http_url(endpoint)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        response = await client.get(endpoint, headers=dict(headers or {}))
        response.raise_for_status()
        payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("OpenAPI 文档必须是 JSON 对象")
    if _spec_version(payload):
        return payload
    raise ValueError("响应不是 OpenAPI 或 Swagger 文档")


def build_openapi_tools(
    spec: Mapping[str, Any],
    *,
    endpoint: str,
    headers: Mapping[str, str] | None = None,
    timeout: float = 30.0,
) -> list[StructuredTool]:
    """每个接口变成一个工具。输入输出字段的 description 会保留。"""
    base_url = _base_url(spec, endpoint)
    default_headers = {str(key): str(value) for key, value in (headers or {}).items()}
    tools: list[StructuredTool] = []
    used: set[str] = set()
    for path, path_item in (spec.get("paths") or {}).items():
        if not isinstance(path_item, dict):
            continue
        path_params = path_item.get("parameters") or []
        for method in _METHODS:
            operation = path_item.get(method)
            if not isinstance(operation, dict):
                continue
            tool = _operation_tool(
                spec,
                method=method,
                path=str(path),
                operation=operation,
                path_params=list(path_params),
                base_url=base_url,
                headers=default_headers,
                timeout=timeout,
                used=used,
            )
            tools.append(tool)
    return tools


def _operation_tool(
    spec: Mapping[str, Any],
    *,
    method: str,
    path: str,
    operation: Mapping[str, Any],
    path_params: list[Any],
    base_url: str,
    headers: dict[str, str],
    timeout: float,
    used: set[str],
) -> StructuredTool:
    params = [_resolve(spec, item) for item in [*path_params, *(operation.get("parameters") or [])]]
    params = [item for item in params if isinstance(item, dict)]
    body_schema = _request_schema(spec, operation, params)
    input_schema = _input_schema(spec, params, body_schema)
    output_schema = _response_schema(spec, operation)
    name = _unique_name(str(operation.get("operationId") or f"{method}_{path}"), used)
    description = _operation_description(operation, method, path)
    path_names = {item["name"] for item in params if item.get("in") == "path" and item.get("name")}
    query_names = {item["name"] for item in params if item.get("in") == "query" and item.get("name")}
    header_names = {item["name"] for item in params if item.get("in") == "header" and item.get("name")}
    body_names = set((input_schema.get("properties") or {})) - path_names - query_names - header_names

    async def _call(**kwargs: Any) -> str:
        return await _request(
            method=method,
            path=path,
            base_url=base_url,
            headers=headers,
            timeout=timeout,
            path_names=path_names,
            query_names=query_names,
            header_names=header_names,
            body_names=body_names,
            arguments=kwargs,
        )

    return StructuredTool(
        name=name,
        description=description,
        args_schema=input_schema,
        coroutine=_call,
        metadata={
            "input_schema": input_schema,
            "output_schema": output_schema,
        },
    )


async def _request(
    *,
    method: str,
    path: str,
    base_url: str,
    headers: dict[str, str],
    timeout: float,
    path_names: set[str],
    query_names: set[str],
    header_names: set[str],
    body_names: set[str],
    arguments: Mapping[str, Any],
) -> str:
    url_path = path
    query: dict[str, Any] = {}
    request_headers = dict(headers)
    body: dict[str, Any] = {}
    for key, value in arguments.items():
        if value is None:
            continue
        if key in path_names:
            url_path = url_path.replace("{" + key + "}", str(value))
        elif key in query_names:
            query[key] = value
        elif key in header_names:
            request_headers[key] = str(value)
        elif key in body_names:
            body[key] = value
    url = _join_url(base_url, url_path)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        response = await client.request(
            method.upper(),
            url,
            params=query or None,
            headers=request_headers or None,
            json=body or None if method.lower() != "get" else None,
        )
        response.raise_for_status()
    content_type = response.headers.get("content-type", "")
    if "json" in content_type:
        return json.dumps(response.json(), ensure_ascii=False)
    return response.text


def _input_schema(
    spec: Mapping[str, Any],
    params: list[dict[str, Any]],
    body_schema: dict[str, Any] | None,
) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    required: list[str] = []
    for param in params:
        location = param.get("in")
        name = param.get("name")
        if location not in {"path", "query", "header"} or not isinstance(name, str) or not name:
            continue
        schema = _resolve(spec, param.get("schema") or _swagger_param_schema(param))
        if not isinstance(schema, dict):
            schema = {}
        properties[name] = _field_schema(spec, schema, fallback=param.get("description"))
        if param.get("required") or location == "path":
            required.append(name)
    if body_schema:
        resolved = _resolve(spec, body_schema)
        if isinstance(resolved, dict) and resolved.get("properties"):
            for name, prop in resolved["properties"].items():
                if name in properties or not isinstance(prop, dict):
                    continue
                properties[name] = _field_schema(spec, prop)
            for name in resolved.get("required") or []:
                if name in properties and name not in required:
                    required.append(name)
        elif isinstance(resolved, dict):
            properties["body"] = _field_schema(spec, resolved, fallback=resolved.get("description"))
            required.append("body")
    return {"type": "object", "properties": properties, "required": required}


def _request_schema(
    spec: Mapping[str, Any],
    operation: Mapping[str, Any],
    params: list[dict[str, Any]],
) -> dict[str, Any] | None:
    body = operation.get("requestBody")
    if isinstance(body, dict):
        content = _resolve(spec, body).get("content") if isinstance(_resolve(spec, body), dict) else None
        if isinstance(content, dict):
            media = content.get("application/json") or next(iter(content.values()), None)
            if isinstance(media, dict) and isinstance(media.get("schema"), dict):
                return media["schema"]
    for param in params:
        if param.get("in") == "body" and isinstance(param.get("schema"), dict):
            return param["schema"]
    return None


def _response_schema(spec: Mapping[str, Any], operation: Mapping[str, Any]) -> dict[str, Any] | None:
    responses = operation.get("responses")
    if not isinstance(responses, dict):
        return None
    for code in ("200", "201", "default"):
        response = responses.get(code)
        schema = _media_schema(spec, response)
        if schema is not None:
            return schema
    for code, response in responses.items():
        if str(code).startswith("2"):
            schema = _media_schema(spec, response)
            if schema is not None:
                return schema
    return None


def _media_schema(spec: Mapping[str, Any], response: Any) -> dict[str, Any] | None:
    resolved = _resolve(spec, response)
    if not isinstance(resolved, dict):
        return None
    content = resolved.get("content")
    if isinstance(content, dict):
        media = content.get("application/json") or next(iter(content.values()), None)
        if isinstance(media, dict) and isinstance(media.get("schema"), dict):
            return _object_view(spec, media["schema"])
    if isinstance(resolved.get("schema"), dict):
        return _object_view(spec, resolved["schema"])
    description = resolved.get("description")
    if isinstance(description, str) and description.strip():
        return {"type": "string", "description": description.strip()}
    return None


def _object_view(spec: Mapping[str, Any], schema: Mapping[str, Any]) -> dict[str, Any]:
    resolved = _resolve(spec, schema)
    if not isinstance(resolved, dict):
        return {}
    if resolved.get("type") == "array" and isinstance(resolved.get("items"), dict):
        item = _resolve(spec, resolved["items"])
        if isinstance(item, dict) and item.get("properties"):
            view = _object_view(spec, item)
            description = resolved.get("description") or item.get("description")
            if description:
                view = {**view, "description": description}
            return view
    properties = {}
    for name, prop in (resolved.get("properties") or {}).items():
        if isinstance(prop, dict):
            properties[name] = _field_schema(spec, prop)
    view: dict[str, Any] = {"type": resolved.get("type") or "object", "properties": properties}
    if resolved.get("required"):
        view["required"] = list(resolved["required"])
    description = resolved.get("description")
    if isinstance(description, str) and description.strip():
        view["description"] = description.strip()
    return view


def _field_schema(
    spec: Mapping[str, Any],
    schema: Mapping[str, Any],
    *,
    fallback: Any = None,
) -> dict[str, Any]:
    resolved = _resolve(spec, schema)
    if not isinstance(resolved, dict):
        resolved = {}
    field: dict[str, Any] = {}
    if resolved.get("type"):
        field["type"] = resolved["type"]
    elif resolved.get("properties"):
        field["type"] = "object"
    description = resolved.get("description") or fallback
    if isinstance(description, str) and description.strip():
        field["description"] = description.strip()
    if isinstance(resolved.get("enum"), list) and resolved["enum"]:
        field["enum"] = resolved["enum"]
    if field.get("type") == "object" and isinstance(resolved.get("properties"), dict):
        nested = {}
        for name, prop in resolved["properties"].items():
            if isinstance(prop, dict):
                nested[name] = _field_schema(spec, prop)
        if nested:
            field["properties"] = nested
    if field.get("type") == "array" and isinstance(resolved.get("items"), dict):
        field["items"] = _field_schema(spec, resolved["items"])
    return field or {"description": str(fallback or "").strip()}


def _resolve(spec: Mapping[str, Any], node: Any, seen: set[str] | None = None) -> Any:
    if not isinstance(node, dict):
        return node
    seen = seen or set()
    if "$ref" in node:
        ref = str(node["$ref"])
        if ref in seen:
            return {"description": node.get("description") or ""}
        target = _lookup_ref(spec, ref)
        resolved = _resolve(spec, target, seen | {ref})
        if isinstance(resolved, dict) and node.get("description") and not resolved.get("description"):
            resolved = {**resolved, "description": node["description"]}
        return resolved
    if isinstance(node.get("allOf"), list):
        return _merge_all_of(spec, node, seen)
    return node


def _merge_all_of(spec: Mapping[str, Any], node: Mapping[str, Any], seen: set[str]) -> dict[str, Any]:
    merged: dict[str, Any] = {
        key: value for key, value in node.items() if key != "allOf"
    }
    properties = dict(merged.get("properties") or {})
    required = list(merged.get("required") or [])
    for part in node.get("allOf") or []:
        resolved = _resolve(spec, part, seen)
        if not isinstance(resolved, dict):
            continue
        properties.update(resolved.get("properties") or {})
        required.extend(resolved.get("required") or [])
        for key in ("description", "type"):
            if not merged.get(key) and resolved.get(key):
                merged[key] = resolved[key]
    if properties:
        merged["type"] = merged.get("type") or "object"
        merged["properties"] = properties
    if required:
        merged["required"] = list(dict.fromkeys(required))
    return merged


def _lookup_ref(spec: Mapping[str, Any], ref: str) -> Any:
    if not ref.startswith("#/"):
        return {"description": ref}
    cursor: Any = spec
    for part in ref[2:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if not isinstance(cursor, dict) or part not in cursor:
            return {"description": ref}
        cursor = cursor[part]
    return cursor


def _swagger_param_schema(param: Mapping[str, Any]) -> dict[str, Any]:
    schema: dict[str, Any] = {}
    if param.get("type"):
        schema["type"] = param["type"]
    if param.get("description"):
        schema["description"] = param["description"]
    if param.get("enum"):
        schema["enum"] = param["enum"]
    if isinstance(param.get("items"), dict):
        schema["items"] = param["items"]
    return schema


def _operation_description(operation: Mapping[str, Any], method: str, path: str) -> str:
    summary = str(operation.get("summary") or "").strip()
    detail = str(operation.get("description") or "").strip()
    if summary and detail and detail != summary:
        return f"{summary}。{detail}"
    return summary or detail or f"{method.upper()} {path}"


def _unique_name(raw: str, used: set[str]) -> str:
    cleaned = _NAME_RE.sub("_", raw).strip("_") or "operation"
    if cleaned[0].isdigit():
        cleaned = f"op_{cleaned}"
    name = cleaned[:64]
    if name not in used:
        used.add(name)
        return name
    index = 2
    while True:
        suffix = f"_{index}"
        candidate = f"{name[:64 - len(suffix)]}{suffix}"
        if candidate not in used:
            used.add(candidate)
            return candidate
        index += 1


def _base_url(spec: Mapping[str, Any], endpoint: str) -> str:
    servers = spec.get("servers")
    if isinstance(servers, list) and servers and isinstance(servers[0], dict):
        url = str(servers[0].get("url") or "")
        if url.startswith("http://") or url.startswith("https://"):
            return url.rstrip("/")
        origin = _origin(endpoint)
        if url.startswith("/"):
            return f"{origin}{url}".rstrip("/")
        return origin
    host = spec.get("host")
    if isinstance(host, str) and host:
        schemes = spec.get("schemes")
        scheme = schemes[0] if isinstance(schemes, list) and schemes else "https"
        base_path = str(spec.get("basePath") or "")
        return f"{scheme}://{host}{base_path}".rstrip("/")
    return _origin(endpoint)


def _join_url(base: str, path: str) -> str:
    if path.startswith("http://") or path.startswith("https://"):
        return path
    return f"{base.rstrip('/')}/{path.lstrip('/')}"


def _origin(endpoint: str) -> str:
    """从文档地址推 API 根。Spring 的 /v3/api-docs 整段去掉，不要留下 /v3。"""
    parsed = urlparse(endpoint)
    path = parsed.path or ""
    for suffix in (
        "/openapi.json",
        "/swagger.json",
        "/v3/api-docs",
        "/v2/api-docs",
        "/api-docs",
    ):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
            break
    else:
        for marker in ("/swagger-ui", "/api-docs"):
            if marker in path:
                path = path.split(marker, 1)[0]
                break
    base = f"{parsed.scheme}://{parsed.netloc}"
    if path and path != "/":
        return f"{base}{path}".rstrip("/")
    return base


def _spec_version(payload: Mapping[str, Any]) -> str:
    for key in ("openapi", "swagger"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _check_http_url(endpoint: str) -> None:
    parsed = urlparse(endpoint)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("OpenAPI 地址必须是 http 或 https")
