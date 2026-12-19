from __future__ import annotations

import os
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .util import load_dotenv

DEFAULT_PORT = 8765
DEFAULT_LOCAL_HOST = "127.0.0.1"
CONTAINER_HOST = "0.0.0.0"


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _int_env(name: str, default: int, errors: list[str]) -> int:
    raw = _env(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        errors.append(f"{name} must be an integer")
        return default
    if not 0 <= value <= 65535:
        errors.append(f"{name} must be between 0 and 65535")
        return default
    return value


def _decimal_env(name: str, errors: list[str]) -> Decimal | None:
    raw = _env(name)
    if not raw:
        return None
    try:
        value = Decimal(raw)
    except InvalidOperation:
        errors.append(f"{name} must be a decimal amount")
        return None
    if not value.is_finite() or value < 0:
        errors.append(f"{name} must be a non-negative finite amount")
        return None
    return value


def _url_env(name: str, errors: list[str]) -> str:
    value = _env(name)
    if value and not value.startswith(("http://", "https://")):
        # Do not echo or retain the value: a URL can embed credentials.
        errors.append(f"{name} must be an http(s) URL")
        return ""
    return value


@dataclass(frozen=True)
class Settings:
    relay_url: str
    relay_key: str = field(repr=False)
    data_dir: Path
    artifacts_dir: Path
    host: str
    port: int
    poll_wait_s: int = 20
    max_workers: int = 8
    model_openai_base_url: str = ""
    model_anthropic_base_url: str = ""
    model_api_key: str = field(default="", repr=False)
    budget_usd: Decimal | None = None
    git_remote: str = field(default="", repr=False)
    workdir: Path | None = None
    config_errors: tuple[str, ...] = ()

    @property
    def db_path(self) -> Path:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        return self.data_dir / "harness.sqlite3"

    @property
    def model_configured(self) -> bool:
        return bool(
            self.model_api_key
            and (self.model_openai_base_url or self.model_anthropic_base_url)
        )


def load_settings() -> Settings:
    env_file = os.environ.get("HARNESS_ENV_FILE")
    load_dotenv(Path(env_file) if env_file else Path.cwd() / ".env")
    errors: list[str] = []

    # The sandbox contract sets PORT; it wins over the local HARNESS_PORT.
    port_name = "PORT" if _env("PORT") else "HARNESS_PORT"
    port = _int_env(port_name, DEFAULT_PORT, errors)

    explicit_host = _env("HARNESS_HOST")
    if explicit_host:
        host = explicit_host
    elif _env("PORT"):
        # A container is reached from outside, so $PORT implies all interfaces.
        host = CONTAINER_HOST
    else:
        host = DEFAULT_LOCAL_HOST

    workdir_raw = _env("SIMHOURS_WORKDIR")
    return Settings(
        relay_url=_env("SIMHOURS_RELAY_URL"),
        relay_key=_env("SIMHOURS_RELAY_KEY"),
        data_dir=Path(os.environ.get("HARNESS_DATA_DIR", "data")),
        artifacts_dir=Path(os.environ.get("HARNESS_ARTIFACTS_DIR", "artifacts")),
        host=host,
        port=port,
        model_openai_base_url=_url_env("SIMHOURS_MODEL_OPENAI_BASE_URL", errors),
        model_anthropic_base_url=_url_env("SIMHOURS_MODEL_ANTHROPIC_BASE_URL", errors),
        model_api_key=_env("SIMHOURS_MODEL_API_KEY"),
        budget_usd=_decimal_env("SIMHOURS_BUDGET_USD", errors),
        git_remote=_env("SIMHOURS_GIT_REMOTE"),
        workdir=Path(workdir_raw).expanduser() if workdir_raw else None,
        config_errors=tuple(errors),
    )
