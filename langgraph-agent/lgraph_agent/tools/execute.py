"""Code Mode: a restricted Python expression runtime that calls the tool catalog.

Mirrors OpenCode's `execute` tool: no imports, no direct filesystem, no timers.
`fetch` is the only network primitive; everything else goes through `tools`.
"""

from __future__ import annotations

import ast
import json
import operator
from typing import Any

import httpx
from langchain_core.tools import StructuredTool, tool

from .context import ToolContext, truncate


class ToolProxy:
    def __init__(self, registry: dict[str, Any], ctx: ToolContext) -> None:
        self._registry = registry
        self._ctx = ctx

    def __getattr__(self, name: str) -> Any:
        target = self._registry.get(name)
        if target is None:
            raise AttributeError(f"unknown tool {name!r}")
        return _CallableTool(target, self._ctx)


class _CallableTool:
    def __init__(self, target: Any, ctx: ToolContext) -> None:
        self._target = target
        self._ctx = ctx

    async def __call__(self, *args: Any, **kwargs: Any) -> str:
        if args:
            raise TypeError("tools.<name>() takes keyword arguments only")
        self._ctx.permissions.require("execute", getattr(self._target, "name", "tool"))
        result = await self._target.ainvoke(kwargs)
        return getattr(result, "content", result) if hasattr(result, "content") else str(result)


class _Fetch:
    def __init__(self, ctx: ToolContext) -> None:
        self._ctx = ctx

    async def __call__(self, url: str, method: str = "GET", headers: dict | None = None,
                       body: Any = None) -> str:
        ctx = self._ctx
        ctx.permissions.require("webfetch", url)
        async with httpx.AsyncClient(follow_redirects=True, timeout=30) as client:
            response = await client.request(method.upper(), url, headers=headers, json=body)
        payload = {"status": response.status_code, "headers": dict(response.headers)}
        text = response.text
        try:
            payload["json"] = response.json()
        except ValueError:
            payload["text"] = truncate(text, ctx.settings.tool_output_chars)
        return truncate(json.dumps(payload, ensure_ascii=False, indent=2), ctx.settings.tool_output_chars)


def build_execute_tool(ctx: ToolContext, registry: dict[str, Any]) -> list[StructuredTool]:
    @tool("execute")
    async def execute(code: str) -> str:
        """Run a small Python snippet that calls tools through `tools.<name>(...)` and `fetch(...)`.

        No imports, filesystem access, or timers. Return the final expression or assign
        `result` to capture output. Example:
            a = tools.read(path="README.md")
            b = tools.glob(pattern="**/*.py", limit=10)
            result = a + \"\\n\" + b
        """
        ctx.permissions.require("execute", "*")
        try:
            tree = ast.parse(code, mode="exec")
        except SyntaxError as exc:
            return f"ESYNTAX: {exc}"
        env: dict[str, Any] = {
            "tools": ToolProxy(registry, ctx),
            "fetch": _Fetch(ctx),
            "json": json,
            "len": len, "str": str, "int": int, "float": float, "bool": bool,
            "list": list, "dict": dict, "set": set, "tuple": tuple,
            "sorted": sorted, "sum": sum, "min": min, "max": max,
            "enumerate": enumerate, "zip": zip,
            "result": "",
        }
        try:
            value = await _exec_body(tree.body, env)
        except Exception as exc:
            return f"EEXECUTE: {type(exc).__name__}: {exc}"
        if value is None:
            value = env.get("result", "")
        return truncate(_stringify(value), ctx.settings.tool_output_chars)

    return [execute]


async def _exec_body(body: list[ast.stmt], env: dict[str, Any]) -> Any:
    value: Any = None
    for node in body:
        if isinstance(node, ast.Assign):
            value = await _eval(node.value, env)
            for target in node.targets:
                if not isinstance(target, ast.Name):
                    raise TypeError("only simple assignments are allowed")
                env[target.id] = value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            env[node.target.id] = await _eval(node.value, env)
        elif isinstance(node, ast.Expr):
            value = await _eval(node.value, env)
        else:
            raise TypeError(f"unsupported statement: {type(node).__name__}")
    return value


async def _eval(node: ast.AST, env: dict[str, Any]) -> Any:
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in env:
            return env[node.id]
        raise NameError(node.id)
    if isinstance(node, ast.Attribute):
        return getattr(await _eval(node.value, env), node.attr)
    if isinstance(node, ast.Call):
        function = await _eval(node.func, env)
        args = [await _eval(item, env) for item in node.args]
        kwargs = {item.arg: await _eval(item.value, env) for item in node.keywords}
        value = function(*args, **kwargs)
        if hasattr(value, "__await__"):
            value = await value
        return value
    if isinstance(node, ast.Dict):
        return {
            await _eval(key, env) if key is not None else None: await _eval(value, env)
            for key, value in zip(node.keys, node.values)
        }
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        values = [await _eval(item, env) for item in node.elts]
        return tuple(values) if isinstance(node, ast.Tuple) else set(values) if isinstance(node, ast.Set) else values
    if isinstance(node, ast.JoinedStr):
        return "".join(
            await _eval(item.value, env) if isinstance(item, ast.FormattedValue) else item.value
            for item in node.values
        )
    if isinstance(node, ast.BinOp):
        left, right = await _eval(node.left, env), await _eval(node.right, env)
        ops = {
            ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
            ast.Div: operator.truediv, ast.Mod: operator.mod,
        }
        return ops[type(node.op)](left, right)
    if isinstance(node, ast.Compare):
        left = await _eval(node.left, env)
        for operator_node, comparator in zip(node.ops, node.comparators):
            right = await _eval(comparator, env)
            ops = {
                ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
                ast.Gt: operator.gt, ast.LtE: operator.le, ast.GtE: operator.ge,
                ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b,
            }
            if not ops[type(operator_node)](left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.BoolOp):
        values = [await _eval(item, env) for item in node.values]
        return all(values) if isinstance(node.op, ast.And) else any(values)
    if isinstance(node, ast.UnaryOp):
        value = await _eval(node.operand, env)
        return -value if isinstance(node.op, ast.USub) else not value
    if isinstance(node, ast.Subscript):
        container = await _eval(node.value, env)
        return container[await _eval(node.slice, env)]
    raise TypeError(f"unsupported expression: {type(node).__name__}")


def _stringify(value: Any) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, indent=2, default=str)
    except (TypeError, ValueError):
        return str(value)
