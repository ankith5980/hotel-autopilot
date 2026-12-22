"""Settings come from environment variables or a local .env file."""
import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_env(path: Path = ROOT / ".env") -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        os.environ.setdefault(name.strip(), value.strip().strip("'\""))


@dataclass
class Config:
    url: str
    key: str
    rps: float
    llm_provider: str
    llm_key: str
    llm_model: str
    llm_base_url: str
    llm2: tuple
    run_dir: Path

    @classmethod
    def load(cls) -> "Config":
        load_env()
        env = os.environ.get
        return cls(
            url=env("HOTEL_URL", "https://ai-interview.azzurrohotels.com/api/hotel/v1").rstrip("/"),
            key=env("HOTEL_KEY", ""),
            rps=float(env("HOTEL_RPS") or 4.4),  # the limit is 5; stay under it
            llm_provider=(env("LLM_PROVIDER") or "").lower(),
            llm_key=env("LLM_KEY", ""),
            llm_model=env("LLM_MODEL", ""),
            llm_base_url=(env("LLM_BASE_URL") or "").rstrip("/"),
            llm2=((env("LLM2_PROVIDER") or "").lower(), env("LLM2_KEY", ""), env("LLM2_MODEL", ""),
                  (env("LLM2_BASE_URL") or "").rstrip("/")),
            run_dir=Path(env("RUN_DIR") or ROOT / "run"),
        )
