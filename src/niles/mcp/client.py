# SPDX-License-Identifier: AGPL-3.0-only
"""MCP client manager -- starts MCP servers and exposes their tools."""

import asyncio
import json
import logging
import os
import re
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path

import yaml
from mcp import ClientSession, StdioServerParameters, stdio_client
from mcp.types import Tool

logger = logging.getLogger(__name__)

# Separator between server name and tool name in prefixed tool names
_SEP = "__"
_STARTUP_TIMEOUT = 30  # seconds
_VALID_TOOL_NAME = re.compile(r"^[a-zA-Z0-9_-]+$")

# Block destructive MCP tools from being exposed to the LLM.
# A tool whose name starts with any of these prefixes (case-insensitive)
# is filtered out during discovery with a warning log.
# This heuristic remains a veto even for explicitly approved tools.
_DESTRUCTIVE_PREFIXES = (
    "delete",
    "remove",
    "drop",
    "destroy",
    "purge",
    "erase",
    "wipe",
    "truncate",
)


@dataclass(frozen=True)
class _Registration:
    session: ClientSession
    tool_name: str
    effect: str


@dataclass(frozen=True)
class PendingWrite:
    name: str
    registration: _Registration
    arguments_json: str


def _expand_env(value: str) -> str:
    """Expand ${VAR} references in a string using os.environ."""

    def _replacer(match: re.Match) -> str:
        var_name = match.group(1)
        if var_name not in os.environ:
            logger.warning("Environment variable ${%s} not set, using empty string", var_name)
        return os.environ.get(var_name, "")

    return re.sub(r"\$\{(\w+)\}", _replacer, value)


class MCPManager:
    """Manages MCP server connections and tool discovery."""

    def __init__(self, config_path: str | Path = "config/mcp_servers.yaml"):
        self._config_path = Path(config_path)
        self._exit_stack = AsyncExitStack()
        # server_name -> ClientSession
        self._sessions: dict[str, ClientSession] = {}
        self._tool_map: dict[str, _Registration] = {}
        # cached OpenAI-format tool definitions
        self._openai_tools: list[dict] = []

    def _load_config(self) -> dict:
        """Load and parse the YAML config file.

        Servers with ``enabled: "false"`` (or env-var expansion resolving to
        a falsy value) are filtered out.  Default is ``"true"`` so existing
        entries without an ``enabled`` key keep working.
        """
        if not self._config_path.exists():
            logger.info("MCP config not found at %s, no servers to start", self._config_path)
            return {}

        with open(self._config_path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}

        servers = data.get("servers", {}) or {}

        active: dict = {}
        for name, config in servers.items():
            enabled = config.pop("enabled", "true")
            if isinstance(enabled, str):
                enabled = _expand_env(enabled)
            if str(enabled).lower() not in ("true", "1", "yes"):
                logger.info("MCP server '%s' disabled via config", name)
                continue
            active[name] = config

        return active

    async def start_all(self) -> None:
        """Start all configured MCP servers and discover their tools."""
        servers = self._load_config()

        if not servers:
            logger.info("No MCP servers configured")
            return

        for name, config in servers.items():
            try:
                await self._start_server(name, config)
            except Exception:
                logger.exception("Failed to start MCP server '%s'", name)

        tool_count = len(self._tool_map)
        server_count = len(self._sessions)
        logger.info("MCP: %d server(s) started, %d tool(s) available", server_count, tool_count)

    async def _start_server(self, name: str, config: dict) -> None:
        """Start a single MCP server and register its tools."""
        policy = config.get("tools")
        if not isinstance(policy, dict) or not policy:
            logger.warning("MCP server '%s' disabled: missing or invalid tools allowlist", name)
            return
        if not _VALID_TOOL_NAME.fullmatch(name) or _SEP in name or name.endswith("_") or name in self._sessions:
            raise ValueError("Invalid or duplicate MCP server name")
        command = config.get("command", "")
        args = config.get("args", [])
        env_config = config.get("env", {})

        # Expand environment variables in env config.
        # Merge with current process env so subprocess inherits PYTHONPATH etc.
        if env_config:
            env = {
                **{k: v for k, v in os.environ.items() if k != "BRAVE_SEARCH_API_KEY"},
                **{k: _expand_env(str(v)) for k, v in env_config.items()},
            }
        else:
            env = None

        params = StdioServerParameters(command=command, args=args, env=env)

        async with asyncio.timeout(_STARTUP_TIMEOUT):
            # Enter the stdio_client context via the exit stack
            read_stream, write_stream = await self._exit_stack.enter_async_context(stdio_client(params))

            session = await self._exit_stack.enter_async_context(ClientSession(read_stream, write_stream))

            await session.initialize()
            self._sessions[name] = session

            # Discover tools
            result = await session.list_tools()

        registered = 0
        for tool in result.tools:
            if not _VALID_TOOL_NAME.fullmatch(tool.name):
                logger.warning("Skipping tool with invalid name: %s", tool.name)
                continue
            if tool.name.lower().startswith(_DESTRUCTIVE_PREFIXES):
                logger.warning(
                    "Blocking destructive MCP tool: %s/%s",
                    name,
                    tool.name,
                )
                continue
            effect = policy.get(tool.name)
            if effect not in ("read", "write") or (name in ("search", "fetch") and effect != "read"):
                logger.warning("Blocking unapproved MCP tool: %s/%s", name, tool.name)
                continue
            prefixed = f"mcp{_SEP}{name}{_SEP}{tool.name}"
            self._tool_map[prefixed] = _Registration(session, tool.name, effect)
            self._openai_tools.append(_mcp_tool_to_openai(prefixed, tool))
            registered += 1

        logger.info(
            "MCP server '%s' started (%d/%d tools registered)",
            name,
            registered,
            len(result.tools),
        )

    def get_openai_tools(self) -> list[dict]:
        """Return MCP tools in OpenAI function-calling format."""
        return self._openai_tools

    def is_mcp_tool(self, name: str) -> bool:
        """Check if a tool name is an MCP tool."""
        return name in self._tool_map

    def tool_effect(self, name: str) -> str | None:
        registration = self._tool_map.get(name)
        return registration.effect if registration else None

    def prepare_write(self, name: str, arguments: dict) -> PendingWrite:
        if self.tool_effect(name) != "write":
            raise PermissionError("MCP write not approved")
        preview = json.dumps(_coerce_arguments(arguments), ensure_ascii=False, allow_nan=False)
        return PendingWrite(name, self._tool_map[name], preview)

    async def execute_confirmed_write(self, pending: PendingWrite) -> bool:
        """Replay exactly the previewed arguments against the same approved session."""
        registration = self._tool_map.get(pending.name)
        if registration is not pending.registration or registration.effect != "write":
            raise PermissionError("MCP registration changed")
        result = await registration.session.call_tool(
            name=registration.tool_name, arguments=json.loads(pending.arguments_json)
        )
        return result.is_error is False

    async def call_tool(self, prefixed_name: str, arguments: dict) -> str:
        """Direct calls are strictly read-only, including text-based agent calls."""
        registration = self._tool_map.get(prefixed_name)
        if not registration or registration.effect != "read":
            raise PermissionError("MCP read not approved")
        result = await registration.session.call_tool(
            name=registration.tool_name, arguments=_coerce_arguments(arguments)
        )

        texts = []
        for c in result.content:
            if hasattr(c, "text"):
                texts.append(c.text)
            else:
                logger.debug("Skipping non-text content item: %s", type(c).__name__)

        if result.is_error:
            return f"Error: {' '.join(texts)}" if texts else "Error: unknown MCP error"

        return "\n".join(texts) if texts else ""

    async def stop_all(self) -> None:
        """Shut down all MCP server connections."""
        await self._exit_stack.aclose()
        self._sessions.clear()
        self._tool_map.clear()
        self._openai_tools.clear()
        logger.info("MCP: all servers stopped")


def _coerce_arguments(arguments: dict) -> dict:
    """Fix argument types that local LLMs get wrong.

    Small models sometimes deliver values as strings instead of the correct
    type (e.g. ``"10"`` instead of ``10``, or ``"['a', 'b']"`` instead of
    ``["a", "b"]``).  This function attempts to recover the intended type.
    """
    result = {}
    for key, value in arguments.items():
        if not isinstance(value, str):
            result[key] = value
            continue
        # Try to parse stringified JSON (lists, objects, numbers, booleans, null)
        try:
            parsed = json.loads(value)
            # Only accept container types and None — plain strings that happen
            # to be valid JSON (e.g. "true", "null") are converted too.
            if isinstance(parsed, (list, dict, int, float, bool)) or parsed is None:
                result[key] = parsed
                continue
        except json.JSONDecodeError, ValueError:
            pass
        # Python-style list literal: "['general', 'history']" → try with
        # double quotes so json.loads can handle it.
        if value.startswith("[") and value.endswith("]"):
            try:
                result[key] = json.loads(value.replace("'", '"'))
                continue
            except json.JSONDecodeError, ValueError:
                pass
        result[key] = value
    return result


def _simplify_schema(schema: dict) -> dict:
    """Simplify a JSON Schema for better compatibility with local LLMs.

    Small models (e.g. llama3.1:8b) struggle with advanced JSON Schema
    features like ``anyOf`` nullable patterns and ``exclusiveMinimum``.
    This function flattens them into simple types that Ollama handles
    reliably.
    """
    if not isinstance(schema, dict):
        return schema

    result = {}
    for key, value in schema.items():
        if key == "anyOf" and isinstance(value, list):
            # anyOf: [{type: "string"}, {type: "null"}] → {type: "string"}
            non_null = [v for v in value if v.get("type") != "null"]
            if len(non_null) == 1:
                result.update(_simplify_schema(non_null[0]))
            else:
                result[key] = [_simplify_schema(v) for v in value]
        elif key == "exclusiveMinimum":
            # Replace exclusiveMinimum with minimum (broadly supported)
            result["minimum"] = value + 1 if isinstance(value, int) else value
        elif key == "properties" and isinstance(value, dict):
            result[key] = {k: _simplify_schema(v) for k, v in value.items()}
        elif isinstance(value, dict):
            result[key] = _simplify_schema(value)
        elif isinstance(value, list):
            result[key] = [_simplify_schema(v) if isinstance(v, dict) else v for v in value]
        else:
            result[key] = value
    return result


def _mcp_tool_to_openai(prefixed_name: str, tool: Tool) -> dict:
    """Convert an MCP Tool to OpenAI function-calling format."""
    schema = tool.input_schema or {"type": "object", "properties": {}}
    return {
        "type": "function",
        "function": {
            "name": prefixed_name,
            "description": tool.description or "",
            "parameters": _simplify_schema(schema),
        },
    }
