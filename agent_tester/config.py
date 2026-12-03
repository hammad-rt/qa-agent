"""Settings from .env and the environment. Secrets are read by name, never logged."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path | None = None) -> None:
    """.env fills what the environment doesn't set; then the per-user settings file overrides both."""
    path = path or ROOT / ".env"
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    from . import user_settings
    user_settings.apply_to_environ()


def write_env_secret(name: str, value: str, path: Path | None = None) -> None:
    """Store a secret in .env (mode 600). Used after a masked prompt; the value is never printed."""
    path = path or ROOT / ".env"
    lines = path.read_text().splitlines() if path.exists() else []
    lines = [l for l in lines if not l.startswith(f"{name}=")]
    lines.append(f"{name}={value}")
    path.write_text("\n".join(lines) + "\n")
    path.chmod(0o600)
    os.environ[name] = value


def env_flag(name: str, default: bool = False) -> bool:
    from .user_settings import get
    v = (get(name, "") or "").strip().lower()
    if not v:
        return default
    return v in ("1", "true", "yes", "on")


@dataclass
class Settings:
    llm_base_url: str
    llm_model: str
    llm_api_key: str
    llm_max_concurrency: int
    redmine_url: str
    redmine_api_key: str
    max_tool_calls_per_case: int
    max_minutes_per_case: int
    runs_dir: Path
    packs_dir: Path
    memory_db: Path
    run_retention: int
    min_free_gb: float
    # Jira (optional). Secrets JIRA_API_TOKEN / JIRA_PAT_TOKEN are read by name and never logged.
    jira_url: str = ""
    jira_mode: str = "auto"           # auto (*.atlassian.net -> mcp, else rest) | mcp | rest | cloud-rest
    jira_auth: str = "auto"           # auto (OAuth > API token > PAT) | oauth | token | pat
    jira_email: str = ""
    jira_api_token: str = ""
    jira_pat_token: str = ""
    jira_mcp_url: str = "https://mcp.atlassian.com/v2/mcp"
    jira_cloud_id: str = ""
    jira_allow_post: bool = False     # "Allow sending results": off = never comment on Jira

    @classmethod
    def load(cls) -> "Settings":
        load_dotenv()
        from .user_settings import get as e       # settings file > environment/.env > default
        return cls(
            llm_base_url=e("LLM_BASE_URL", "https://ai.rolustech.com/v1"),
            llm_model=e("LLM_MODEL", "gemma4"),
            llm_api_key=e("LLM_API_KEY", "none"),
            llm_max_concurrency=int(e("LLM_MAX_CONCURRENCY", "2")),
            redmine_url=e("REDMINE_URL", "https://redmine.rolustech.com").rstrip("/"),
            redmine_api_key=e("REDMINE_API_KEY", ""),
            max_tool_calls_per_case=int(e("MAX_TOOL_CALLS_PER_CASE", "40")),
            max_minutes_per_case=int(e("MAX_MINUTES_PER_CASE", "15")),
            runs_dir=Path(e("RUNS_DIR", str(ROOT / "runs"))),
            packs_dir=Path(e("PACKS_DIR", str(ROOT / "packs"))),
            memory_db=Path(e("MEMORY_DB", str(ROOT / "memory" / "memory.db"))),
            run_retention=int(e("RUN_RETENTION", "5")),
            min_free_gb=float(e("MIN_FREE_GB", "5")),
            jira_url=e("JIRA_URL", "").strip().rstrip("/"),
            jira_mode=(e("JIRA_MODE", "auto").strip().lower() or "auto"),
            jira_auth=(e("JIRA_AUTH", "auto").strip().lower() or "auto"),
            jira_email=e("JIRA_EMAIL", "").strip(),
            jira_api_token=e("JIRA_API_TOKEN", ""),
            jira_pat_token=e("JIRA_PAT_TOKEN", ""),
            jira_mcp_url=(e("JIRA_MCP_URL", "").strip() or "https://mcp.atlassian.com/v2/mcp"),
            jira_cloud_id=e("JIRA_CLOUD_ID", "").strip(),
            jira_allow_post=env_flag("JIRA_ALLOW_POST"),
        )


JOBS = ("planner", "tester", "judge", "vision")


def job_model(settings: "Settings", job: str) -> tuple[str, str, str]:
    """Route a job to its own model. LLM_<JOB>_MODEL / LLM_<JOB>_BASE_URL / LLM_<JOB>_API_KEY override the main
    LLM_* settings, e.g. LLM_VISION_MODEL=qwen2.5vl:3b LLM_VISION_BASE_URL=http://localhost:11434/v1 for a local
    Ollama model. Unset means the main model (gemma4)."""
    from .user_settings import get as e       # settings file > environment/.env
    j = job.upper()
    return (e(f"LLM_{j}_BASE_URL") or settings.llm_base_url,
            e(f"LLM_{j}_MODEL") or settings.llm_model,
            e(f"LLM_{j}_API_KEY") or settings.llm_api_key)
