"""Environment and directory configuration for semantic-modelling-benchmarks."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:
    def load_dotenv(dotenv_path: Path | None = None, override: bool = False) -> bool:
        if not dotenv_path or not Path(dotenv_path).is_file():
            return False
        for raw_line in Path(dotenv_path).read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip("'\"")
            if key and (override or key not in os.environ):
                os.environ[key] = val
        return True

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = REPO_ROOT / "data"
MODELS_DIR = REPO_ROOT / "models"
RUNS_DIR = REPO_ROOT / "runs"
RESULTS_DIR = REPO_ROOT / "results"


@dataclass(frozen=True)
class Settings:
    bytegenie_api_key: str
    bytegenie_api_url: str
    bytegenie_model_id: str
    hf_token: str

    mysql_host: str
    mysql_port: int
    mysql_root_password: str
    mysql_reader_user: str
    mysql_reader_password: str

    postgres_host: str
    postgres_port: int
    postgres_user: str
    postgres_password: str
    postgres_reader_user: str
    postgres_reader_password: str

    def mysql_admin_kwargs(self, database: str | None = None) -> dict[str, object]:
        cfg: dict[str, object] = {
            "host": self.mysql_host,
            "port": self.mysql_port,
            "user": "root",
            "password": self.mysql_root_password,
        }
        if database:
            cfg["database"] = database
        return cfg

    def mysql_reader_kwargs(self, database: str) -> dict[str, object]:
        return {
            "host": self.mysql_host,
            "port": self.mysql_port,
            "user": self.mysql_reader_user,
            "password": self.mysql_reader_password,
            "database": database,
        }

    def mysql_container_reader_dsn(self, database: str, service_host: str = "mysql") -> str:
        from urllib.parse import quote

        u = quote(self.mysql_reader_user, safe="")
        p = quote(self.mysql_reader_password, safe="")
        d = quote(database, safe="")
        return f"mysql://{u}:{p}@{service_host}:3306/{d}"

    def postgres_container_reader_dsn(self, database: str, service_host: str = "postgres") -> str:
        from urllib.parse import quote

        u = quote(self.postgres_reader_user, safe="")
        p = quote(self.postgres_reader_password, safe="")
        d = quote(database, safe="")
        return f"postgresql://{u}:{p}@{service_host}:5432/{d}"


def load_settings(env_file: Path | None = None) -> Settings:
    load_dotenv(env_file or (REPO_ROOT / ".env"), override=False)
    return Settings(
        bytegenie_api_key=os.environ.get("BYTEGENIE_API_KEY", "").strip(),
        bytegenie_api_url=os.environ.get("BYTEGENIE_API_URL", "https://api.byte-genie.com").strip().rstrip("/"),
        bytegenie_model_id=os.environ.get("BYTEGENIE_MODEL_ID", "").strip(),
        hf_token=os.environ.get("HF_TOKEN", "").strip(),
        mysql_host=os.environ.get("MYSQL_HOST", "127.0.0.1").strip(),
        mysql_port=int(os.environ.get("MYSQL_PORT", "3307")),
        mysql_root_password=os.environ.get("MYSQL_ROOT_PASSWORD", "bench-root-pw"),
        mysql_reader_user=os.environ.get("MYSQL_READER_USER", "bench_reader"),
        mysql_reader_password=os.environ.get("MYSQL_READER_PASSWORD", "bench-readonly-pw"),
        postgres_host=os.environ.get("POSTGRES_HOST", "127.0.0.1").strip(),
        postgres_port=int(os.environ.get("POSTGRES_PORT", "5439")),
        postgres_user=os.environ.get("POSTGRES_USER", "postgres").strip(),
        postgres_password=os.environ.get("POSTGRES_PASSWORD", "bench-root-pw"),
        postgres_reader_user=os.environ.get("POSTGRES_READER_USER", "bench_reader").strip(),
        postgres_reader_password=os.environ.get("POSTGRES_READER_PASSWORD", "bench-readonly-pw"),
    )
