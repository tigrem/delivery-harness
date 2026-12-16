from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from .util import load_dotenv


@dataclass(frozen=True)
class Settings:
    relay_url: str
    relay_key: str
    data_dir: Path
    artifacts_dir: Path
    host: str
    port: int
    poll_wait_s: int = 20
    max_workers: int = 8

    @property
    def db_path(self) -> Path:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        return self.data_dir / "harness.sqlite3"


def load_settings() -> Settings:
    env_file = os.environ.get("HARNESS_ENV_FILE")
    load_dotenv(Path(env_file) if env_file else Path.cwd() / ".env")
    return Settings(
        relay_url=os.environ.get("SIMHOURS_RELAY_URL", "").strip(),
        relay_key=os.environ.get("SIMHOURS_RELAY_KEY", "").strip(),
        data_dir=Path(os.environ.get("HARNESS_DATA_DIR", "data")),
        artifacts_dir=Path(os.environ.get("HARNESS_ARTIFACTS_DIR", "artifacts")),
        host=os.environ.get("HARNESS_HOST", "127.0.0.1"),
        port=int(os.environ.get("HARNESS_PORT", "8765")),
    )
