from dataclasses import dataclass
import os
from pathlib import Path


def load_dotenv(path: Path | None = None) -> Path | None:
    """Load unset environment variables from a dotenv file."""
    dotenv_path = path or Path.cwd() / ".env"
    if not dotenv_path.is_file():
        return None

    for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if value and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)
    return dotenv_path


@dataclass(frozen=True)
class Settings:
    """Runtime configuration for the BeeCurious service."""
    host: str
    port: int
    provider: str
    model: str
    default_agent_id: str
    default_agent_version: str
    openai_api_key: str | None
    openai_base_url: str
    openai_org_id: str | None
    openai_project_id: str | None
    loki_url: str
    loki_username: str
    loki_password: str | None
    # Operational limits (tunable; see docs/protocol-v2-service.md).
    model_timeout_s: float = 15.0
    provider_workers: int = 2
    provider_backlog: int = 8
    max_sessions: int = 16
    session_idle_ttl_s: float = 1800.0
    max_body_bytes: int = 1024 * 1024
    body_read_timeout_s: float = 2.0
    max_handlers: int = 16
    # "" -> logs/beecurious-diagnostics.jsonl ; "off" disables ; else a file path.
    diagnostics_path: str = ""

    @classmethod
    def from_environment(cls) -> "Settings":
        """Build service settings from the current process environment."""
        return cls(
            host=os.getenv("BEECURIOUS_HOST", "127.0.0.1"),
            port=int(os.getenv("BEECURIOUS_PORT", "8765")),
            provider=os.getenv("BEECURIOUS_AGENT_PROVIDER", "mock").lower(),
            model=os.getenv("BEECURIOUS_MODEL", "gpt-5.2"),
            default_agent_id=os.getenv("BEECURIOUS_DEFAULT_AGENT", "bip").lower(),
            default_agent_version=os.getenv(
                "BEECURIOUS_DEFAULT_AGENT_VERSION", "1.0"
            ),
            openai_api_key=os.getenv("OPENAI_API_KEY"),
            openai_base_url=os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1"),
            openai_org_id=os.getenv("OPENAI_ORG_ID"),
            openai_project_id=os.getenv("OPENAI_PROJECT_ID"),
            loki_url=os.getenv(
                "LOKI_URL", "https://loki-beetrap.interplaylab.io"
            ),
            loki_username=os.getenv("LOKI_USER", "beetrap"),
            loki_password=os.getenv("LOKI_PASSWORD"),
            model_timeout_s=_env_float("BEECURIOUS_MODEL_TIMEOUT_S", 15.0, 1.0, 19.0),
            provider_workers=_env_int("BEECURIOUS_PROVIDER_WORKERS", 2, 1, 8),
            provider_backlog=_env_int("BEECURIOUS_PROVIDER_BACKLOG", 8, 1, 256),
            max_sessions=_env_int("BEECURIOUS_MAX_SESSIONS", 16, 1, 1000),
            session_idle_ttl_s=_env_float("BEECURIOUS_SESSION_IDLE_TTL_S", 1800.0, 1.0, 86400.0),
            max_body_bytes=_env_int("BEECURIOUS_MAX_BODY_BYTES", 1024 * 1024, 1024, 16 * 1024 * 1024),
            body_read_timeout_s=_env_float("BEECURIOUS_BODY_READ_TIMEOUT_S", 2.0, 0.1, 30.0),
            max_handlers=_env_int("BEECURIOUS_MAX_HANDLERS", 16, 1, 256),
            diagnostics_path=os.getenv("BEECURIOUS_DIAGNOSTICS", ""),
        )


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        return default
    return min(maximum, max(minimum, value))


def _env_float(name: str, default: float, minimum: float, maximum: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except ValueError:
        return default
    return min(maximum, max(minimum, value))
