"""Configuration for the LangGraph OpenCode-style agent.

Every value can be set through the environment or one of the `.env` files in
`agent/`, the repository root, or the WireUp backend. Missing values are
discovered from the WireUp deployment instead of failing startup, so the agent
auto-connects to MCP and to the free-model relay with zero manual setup.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

try:  # optional; the repo already depends on python-dotenv
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    def load_dotenv(*_args: object, **_kwargs: object) -> bool:
        return False

AGENT_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = AGENT_DIR.parent

BEDROCK_MODELS = (
    "moonshotai.kimi-k2.5",
    "global.anthropic.claude-sonnet-5",
    "amazon.nova-pro-v1:0",
    "amazon.nova-lite-v1:0",
    "openai.gpt-5.6-luna",
    "openai.gpt-5.6-terra",
    "openai.gpt-5.6-sol",
)

RELAY_MODELS = (
    "auto",
    "big-pickle",
    "nemotron-3.5-lightning-free",
    "deepseek-v4.1-flash-free",
    "glm-5.3-flash-free",
    "mimo-v2.6-flash-free",
    "flint-40b-free",
    "beam-free",
    "nemotron-3-ultra-free",
    "nemotron-3.5-super-vl-free",
)


def _env(*names: str) -> str:
    for name in names:
        value = os.getenv(name, "").strip()
        if value:
            return value
    return ""


def load_environment() -> None:
    """Load .env files from specific to general without overriding real env vars."""
    for path in (AGENT_DIR / ".env", REPO_ROOT / ".env", REPO_ROOT / "backend" / ".env"):
        if path.is_file():
            load_dotenv(path, override=False)


@dataclass(slots=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = 4097
    api_key: str = ""

    admin_password: str = ""
    admin_token: str = ""
    admin_secret: str = ""
    allowlist_enabled: bool = False
    allowlist_path: Path = field(default_factory=lambda: AGENT_DIR / "data" / "allowlist.json")
    user_header: str = "X-Agent-User"
    admin_session_hours: int = 12

    provider: str = "auto"
    openai_model: str = "auto"
    openai_api_key: str = ""
    openai_base_url: str = ""

    aws_region: str = "us-east-1"
    bedrock_region: str = ""
    bedrock_model: str = "moonshotai.kimi-k2.5"
    bedrock_transport: str = "converse"
    bedrock_endpoint_url: str = ""
    bedrock_bearer_token: str = ""
    aws_access_key_id: str = ""
    aws_secret_access_key: str = ""
    aws_session_token: str = ""

    mcp_url: str = ""
    mcp_token: str = ""

    workspace: Path = field(default_factory=Path.cwd)
    max_steps: int = 40
    recursion_limit: int = 160
    checkpoint_path: str = ""
    codemode: bool = False
    tool_output_chars: int = 50_000
    shell_timeout_ms: int = 120_000
    web_timeout_s: int = 120
    skill_dirs: tuple[str, ...] = ()

    @classmethod
    def from_env(cls) -> "Settings":
        load_environment()
        port = _env("PORT", "AGENT_PORT")
        backend_port = _env("BACKEND_PORT") or "8000"
        relax_token = _env("RELAY_TOKEN", "OPENCODE_SERVER_PASSWORD")
        relay_url = _env("RELAY_URL", "RELAY_BASE").rstrip("/")
        base_url = _env("OPENAI_BASE_URL")
        if not base_url and relax_token:
            base_url = f"{relay_url}/v1" if relay_url else "http://127.0.0.1:10000/v1"

        admin_password = _env("AGENT_ADMIN_PASSWORD", "ADMIN_PASSWORD")
        admin_token = _env("AGENT_ADMIN_TOKEN")
        allowlist_raw = _env("AGENT_ALLOWLIST_ENABLED", "ALLOWLIST_ENABLED").lower()
        if allowlist_raw in {"1", "true", "yes", "on"}:
            allowlist_enabled = True
        elif allowlist_raw in {"0", "false", "no", "off"}:
            allowlist_enabled = False
        else:
            # Setting an admin credential turns on the allowlist by default.
            allowlist_enabled = bool(admin_password or admin_token)
        raw_allowlist_path = _env("AGENT_ALLOWLIST_FILE")
        allowlist_path = (
            Path(raw_allowlist_path).expanduser()
            if raw_allowlist_path
            else AGENT_DIR / "data" / "allowlist.json"
        )
        if not allowlist_path.is_absolute():
            allowlist_path = (REPO_ROOT / allowlist_path).resolve()

        raw_workspace = _env("WORKSPACE", "WIREUP_PROJECTS_DIR")
        workspace = Path(raw_workspace).expanduser() if raw_workspace else REPO_ROOT
        if not workspace.is_absolute():
            workspace = (REPO_ROOT / workspace).resolve()

        return cls(
            host=_env("HOST", "AGENT_HOST") or "127.0.0.1",
            port=int(port) if port.isdigit() else 4097,
            api_key=_env("AGENT_API_KEY"),
            admin_password=admin_password,
            admin_token=admin_token,
            admin_secret=_env("AGENT_ADMIN_SECRET") or admin_password or admin_token,
            allowlist_enabled=allowlist_enabled,
            allowlist_path=allowlist_path,
            user_header=_env("AGENT_USER_HEADER") or "X-Agent-User",
            admin_session_hours=_int_env("AGENT_ADMIN_SESSION_HOURS", 12),
            provider=_env("PROVIDER", "MODEL_PROVIDER") or "auto",
            openai_model=_env("OPENAI_MODEL", "OPENCODE_MODEL") or "auto",
            openai_api_key=_env("OPENAI_API_KEY") or relax_token,
            openai_base_url=base_url,
            aws_region=_env("AWS_REGION", "AWS_DEFAULT_REGION") or "us-east-1",
            bedrock_region=_env("BEDROCK_REGION"),
            bedrock_model=_env("BEDROCK_DEFAULT_MODEL") or "moonshotai.kimi-k2.5",
            bedrock_transport=_env("BEDROCK_TRANSPORT") or "converse",
            bedrock_endpoint_url=_env("BEDROCK_ENDPOINT_URL"),
            bedrock_bearer_token=_env("AWS_BEARER_TOKEN_BEDROCK", "BEDROCK_API_KEY"),
            aws_access_key_id=_env("AWS_ACCESS_KEY_ID", "BEDROCK_ACCESS_KEY_ID"),
            aws_secret_access_key=_env("AWS_SECRET_ACCESS_KEY", "BEDROCK_SECRET_ACCESS_KEY"),
            aws_session_token=_env("AWS_SESSION_TOKEN"),
            mcp_url=_env("WIREUP_MCP_URL") or f"http://127.0.0.1:{backend_port}/api/mcp/http",
            mcp_token=_env("WIREUP_MCP_TOKEN", "WIREUP_ACCESS_TOKEN"),
            workspace=workspace,
            max_steps=_int_env("MAX_STEPS", 40),
            recursion_limit=_int_env("RECURSION_LIMIT", 160),
            checkpoint_path=_env("CHECKPOINT_PATH"),
            codemode=_env("CODEMODE").lower() in {"1", "true", "yes", "on"},
            tool_output_chars=_int_env("TOOL_OUTPUT_CHARS", 50_000),
            shell_timeout_ms=_int_env("SHELL_TIMEOUT_MS", 120_000),
            web_timeout_s=_int_env("WEB_TIMEOUT_S", 120),
            skill_dirs=tuple(
                item.strip() for item in _env("SKILL_DIRS").split(",") if item.strip()
            ),
        )

    def model_catalog(self) -> list[dict]:
        models: list[dict] = []
        openai_ids = (self.openai_model,) if self.openai_model not in RELAY_MODELS else RELAY_MODELS
        for model_id in openai_ids:
            models.append({"id": model_id, "object": "model", "owned_by": "openai-compatible"})
        for model_id in BEDROCK_MODELS:
            models.append({"id": model_id, "object": "model", "owned_by": "amazon-bedrock"})
        return models

    def bedrock_configured(self) -> bool:
        return bool(self.aws_region and (self.bedrock_bearer_token or self.aws_access_key_id))

    def openai_configured(self) -> bool:
        return bool(self.openai_api_key or self.openai_base_url)


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    try:
        return int(raw)
    except ValueError:
        return default
