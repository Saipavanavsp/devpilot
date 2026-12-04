import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

from devpilot.sandbox import DEFAULT_BASE_IMAGE

PROVIDERS = {"anthropic", "gemini", "ollama"}
EMBEDDING_PROVIDERS = {"hash", "ollama", "gemini", "sentence-transformers"}
SEVERITIES = ("low", "medium", "high", "critical")
DEFAULT_MODELS = {
    "anthropic": "claude-sonnet-5-5",
    "gemini": "gemini-3.6-flash",
    "ollama": "qwen3:8b",
}
API_KEY_VARS = {"anthropic": "ANTHROPIC_API_KEY", "gemini": "GOOGLE_API_KEY"}


@dataclass(frozen=True)
class ModelPrice:
    """USD per million tokens."""

    input: float
    output: float
    cache_read: float
    cache_write: float


MODEL_PRICES: dict[str, ModelPrice] = {
    "claude-sonnet-5-5": ModelPrice(input=2.00, output=10.00, cache_read=0.20, cache_write=2.50),
    "claude-opus-5-5": ModelPrice(input=4.00, output=20.00, cache_read=0.20, cache_write=5.00),
    "claude-haiku-5-5": ModelPrice(input=0.10, output=0.50, cache_read=0.01, cache_write=0.125),
    "claude-fable-5-1": ModelPrice(input=10.00, output=50.00, cache_read=0.25, cache_write=12.50),
    "gemini-3.6-flash": ModelPrice(input=1.50, output=7.50, cache_read=0.15, cache_write=0.0),
    "gemini-3-flash-preview": ModelPrice(input=0.50, output=3.00, cache_read=0.05, cache_write=0.0),
    "gemini-3.1-flash-lite": ModelPrice(input=0.25, output=1.50, cache_read=0.025, cache_write=0.0),
}

# Unknown models are priced at the most expensive tier so the cost limit errs on the safe side.
FALLBACK_PRICE = max(MODEL_PRICES.values(), key=lambda price: price.output)
# Local models cost nothing per token; the token limit still bounds a run.
FREE_PRICE = ModelPrice(input=0.0, output=0.0, cache_read=0.0, cache_write=0.0)


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Settings:
    # Secrets are left out of repr so they can't leak into tracebacks or logs.
    anthropic_api_key: str | None = field(repr=False)
    github_token: str | None = field(repr=False)
    google_api_key: str | None = field(default=None, repr=False)
    provider: str = "anthropic"
    model: str = DEFAULT_MODELS["anthropic"]
    effort: str = "medium"
    max_steps: int = 40
    max_cost_usd: float = 2.0
    max_tokens: int = 1_500_000
    command_timeout: int = 120
    sandbox_image: str = DEFAULT_BASE_IMAGE
    sandbox_network: bool = False
    sandbox_install_deps: bool = True
    ollama_url: str = "http://localhost:11434"
    ollama_num_ctx: int = 32_768
    runs_dir: Path = Path("runs")
    workspace_dir: Path = Path("workspace")
    # Web UI access control.
    web_token: str | None = field(default=None, repr=False)
    web_max_jobs: int = 2
    web_runs_per_hour: int = 20
    web_allowed_repos: tuple[str, ...] = ()
    web_allowed_hosts: tuple[str, ...] = ()
    # Multi-agent workflow.
    max_repair_iterations: int = 3
    max_plan_attempts: int = 2
    require_plan_approval: bool = False
    generate_tests: bool = True
    block_severity: str = "high"
    # Explicit opt-in: a fallback sends the repository's code to a second provider.
    fallback_provider: str | None = None
    fallback_model: str | None = None
    provider_max_retries: int = 2
    # Repository index and engineering memory.
    embedding_provider: str = "hash"
    embedding_model: str | None = None
    retrieval_token_budget: int = 6_000
    # None means "unless the provider is local": the audit sends package names to osv.dev.
    dependency_audit: bool | None = None
    # Sandbox limits.
    sandbox_memory: str = "1g"
    sandbox_cpus: float = 2.0
    sandbox_pids: int = 256
    sandbox_semgrep: bool = False
    # Persistence and the multi-user server. URLs can carry passwords.
    database_url: str | None = field(default=None, repr=False)
    redis_url: str | None = field(default=None, repr=False)
    secret_key: str | None = field(default=None, repr=False)
    allow_registration: bool = False
    session_hours: int = 12
    local_repos_dir: Path | None = None
    legacy_api: bool = True
    log_json: bool = False

    @property
    def resolved_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite:///{(self.runs_dir.resolve() / 'devpilot.db').as_posix()}"

    @property
    def audit_dependencies(self) -> bool:
        if self.dependency_audit is None:
            return self.provider != "ollama"
        return self.dependency_audit

    def require_api_key(self) -> str:
        if self.provider == "ollama":
            return ""  # local models need no key
        key = self.google_api_key if self.provider == "gemini" else self.anthropic_api_key
        if not key:
            raise ConfigError(
                f"{API_KEY_VARS[self.provider]} is not set. Add it to your .env file."
            )
        return key

    def require_github_token(self) -> str:
        if not self.github_token:
            raise ConfigError("GITHUB_TOKEN is not set. Add it to your .env file.")
        return self.github_token

    @property
    def price(self) -> ModelPrice:
        return price_for(self.provider, self.model)


def price_for(provider: str, model: str) -> ModelPrice:
    if provider == "ollama":
        return FREE_PRICE
    return MODEL_PRICES.get(model, FALLBACK_PRICE)


def _int(name: str, default: int, minimum: int | None = None) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name} must be at least {minimum}, got {value}")
    return value


def _float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _list(name: str) -> tuple[str, ...]:
    raw = os.environ.get(name) or ""
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _choice(name: str, default: str, allowed: set[str]) -> str:
    value = (os.environ.get(name) or default).strip().lower()
    if value not in allowed:
        raise ConfigError(f"{name} must be one of {', '.join(sorted(allowed))}, got {value!r}")
    return value


def load_settings(env_file: str | Path | None = ".env") -> Settings:
    """Build settings from the environment, after loading values from env_file if it exists.

    Variables already set in the process environment win over the file.
    """
    if env_file is not None and Path(env_file).is_file():
        load_dotenv(env_file, override=False)

    provider = _choice("DEVPILOT_PROVIDER", "anthropic", PROVIDERS)
    fallback = os.environ.get("DEVPILOT_FALLBACK_PROVIDER") or None
    if fallback:
        fallback = _choice("DEVPILOT_FALLBACK_PROVIDER", fallback, PROVIDERS)
    audit = os.environ.get("DEVPILOT_DEPENDENCY_AUDIT")
    local_repos = os.environ.get("DEVPILOT_LOCAL_REPOS_DIR")
    return Settings(
        anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY") or None,
        github_token=os.environ.get("GITHUB_TOKEN") or None,
        google_api_key=os.environ.get("GOOGLE_API_KEY") or None,
        provider=provider,
        model=os.environ.get("DEVPILOT_MODEL") or DEFAULT_MODELS[provider],
        effort=_choice("DEVPILOT_EFFORT", "medium", {"low", "medium", "high", "xhigh", "max"}),
        max_steps=_int("DEVPILOT_MAX_STEPS", 40),
        max_cost_usd=_float("DEVPILOT_MAX_COST_USD", 2.0),
        max_tokens=_int("DEVPILOT_MAX_TOKENS", 1_500_000),
        command_timeout=_int("DEVPILOT_COMMAND_TIMEOUT", 120),
        sandbox_image=os.environ.get("DEVPILOT_SANDBOX_IMAGE") or DEFAULT_BASE_IMAGE,
        sandbox_network=_bool("DEVPILOT_SANDBOX_NETWORK", False),
        sandbox_install_deps=_bool("DEVPILOT_SANDBOX_INSTALL_DEPS", True),
        ollama_url=os.environ.get("OLLAMA_URL") or "http://localhost:11434",
        ollama_num_ctx=_int("DEVPILOT_OLLAMA_NUM_CTX", 32_768),
        runs_dir=Path(os.environ.get("DEVPILOT_RUNS_DIR") or "runs"),
        workspace_dir=Path(os.environ.get("DEVPILOT_WORKSPACE_DIR") or "workspace"),
        web_token=os.environ.get("DEVPILOT_WEB_TOKEN") or None,
        web_max_jobs=_int("DEVPILOT_WEB_MAX_JOBS", 2),
        web_runs_per_hour=_int("DEVPILOT_WEB_RUNS_PER_HOUR", 20),
        web_allowed_repos=_list("DEVPILOT_WEB_ALLOWED_REPOS"),
        web_allowed_hosts=_list("DEVPILOT_WEB_ALLOWED_HOSTS"),
        max_repair_iterations=_int("DEVPILOT_MAX_REPAIR_ITERATIONS", 3, minimum=0),
        max_plan_attempts=_int("DEVPILOT_MAX_PLAN_ATTEMPTS", 2, minimum=1),
        require_plan_approval=_bool("DEVPILOT_REQUIRE_PLAN_APPROVAL", False),
        generate_tests=_bool("DEVPILOT_GENERATE_TESTS", True),
        block_severity=_choice("DEVPILOT_BLOCK_SEVERITY", "high", set(SEVERITIES)),
        fallback_provider=fallback,
        fallback_model=os.environ.get("DEVPILOT_FALLBACK_MODEL")
        or (DEFAULT_MODELS[fallback] if fallback else None),
        provider_max_retries=_int("DEVPILOT_PROVIDER_MAX_RETRIES", 2, minimum=0),
        embedding_provider=_choice("DEVPILOT_EMBEDDING_PROVIDER", "hash", EMBEDDING_PROVIDERS),
        embedding_model=os.environ.get("DEVPILOT_EMBEDDING_MODEL") or None,
        retrieval_token_budget=_int("DEVPILOT_RETRIEVAL_TOKEN_BUDGET", 6_000, minimum=500),
        dependency_audit=_bool("DEVPILOT_DEPENDENCY_AUDIT", False) if audit else None,
        sandbox_memory=os.environ.get("DEVPILOT_SANDBOX_MEMORY") or "1g",
        sandbox_cpus=_float("DEVPILOT_SANDBOX_CPUS", 2.0),
        sandbox_pids=_int("DEVPILOT_SANDBOX_PIDS", 256, minimum=16),
        sandbox_semgrep=_bool("DEVPILOT_SANDBOX_SEMGREP", False),
        database_url=os.environ.get("DEVPILOT_DATABASE_URL") or None,
        redis_url=os.environ.get("DEVPILOT_REDIS_URL") or None,
        secret_key=os.environ.get("DEVPILOT_SECRET_KEY") or None,
        allow_registration=_bool("DEVPILOT_ALLOW_REGISTRATION", False),
        session_hours=_int("DEVPILOT_SESSION_HOURS", 12, minimum=1),
        local_repos_dir=Path(local_repos) if local_repos else None,
        legacy_api=_bool("DEVPILOT_LEGACY_API", True),
        log_json=_bool("DEVPILOT_LOG_JSON", False),
    )
