"""Environment settings, policy file and price list."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import yaml
from pydantic import Field

from apex.models import Model, Money


class ConfigError(Exception):
    """Configuration the operator has to fix; the message says how."""


def load_dotenv(path: Path = Path(".env")) -> None:
    """Real environment variables win over the file."""
    if not path.is_file():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name) or default


def _flag(name: str) -> bool:
    return _env(name).strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    database_url: str
    admin_database_url: str
    llm_backend: str
    model: str
    effort: str
    llm_timeout: float
    llm_max_retries: int
    llm_base_url: str
    llm_api_key: str
    llm_max_rpm: float
    llm_max_output_tokens: int
    max_cost_per_invoice: Decimal
    read_only: bool
    api_key: str
    data_dir: Path
    traces_dir: Path
    reports_dir: Path
    policy_file: Path
    pricing_file: Path
    migrations_dir: Path

    @property
    def inbox_dir(self) -> Path:
        return self.data_dir / "inbox"


def get_settings() -> Settings:
    """Read on every call, so tests and the CLI can change the environment."""
    return Settings(
        database_url=_env("APEX_DATABASE_URL"),
        admin_database_url=_env("APEX_ADMIN_DATABASE_URL"),
        llm_backend=_env("APEX_LLM_BACKEND", "anthropic"),
        model=_env("APEX_MODEL"),
        effort=_env("APEX_EFFORT"),
        llm_timeout=float(_env("APEX_LLM_TIMEOUT_SECONDS", "120")),
        llm_max_retries=int(_env("APEX_LLM_MAX_RETRIES", "4")),
        llm_base_url=_env("APEX_LLM_BASE_URL"),
        llm_api_key=_env("APEX_LLM_API_KEY"),
        llm_max_rpm=float(_env("APEX_LLM_MAX_RPM", "0")),
        llm_max_output_tokens=int(_env("APEX_LLM_MAX_OUTPUT_TOKENS", "8000")),
        max_cost_per_invoice=Decimal(_env("APEX_MAX_COST_PER_INVOICE_USD", "0.50")),
        read_only=_flag("APEX_READ_ONLY"),
        api_key=_env("APEX_API_KEY"),
        data_dir=Path(_env("APEX_DATA_DIR", "data")),
        traces_dir=Path(_env("APEX_TRACES_DIR", "traces")),
        reports_dir=Path(_env("APEX_REPORTS_DIR", "reports")),
        policy_file=Path(_env("APEX_POLICY_FILE", "config/policy.yaml")),
        pricing_file=Path(_env("APEX_PRICING_FILE", "config/pricing.yaml")),
        migrations_dir=Path(_env("APEX_MIGRATIONS_DIR", "migrations")),
    )


class Policy(Model):
    version: int
    price_variance_tolerance_pct: Decimal = Field(ge=0)
    price_variance_tolerance_abs: Money = Field(ge=0)
    quantity_tolerance: Decimal = Field(ge=0)
    min_field_confidence: float = Field(ge=0, le=1)
    auto_post_max_total: dict[str, Money]
    supplier_fuzzy_min_score: float = Field(ge=0, le=1)
    near_duplicate_min_similarity: float = Field(ge=0, le=1)
    policy_version: str = ""  # hash of the file, filled by load_policy


def load_policy(path: Path) -> Policy:
    raw = path.read_bytes()
    data = yaml.safe_load(raw)
    # YAML reads 2.0 as a float: go through str so the tolerance is the decimal that was typed.
    for key in ("price_variance_tolerance_pct", "quantity_tolerance"):
        data[key] = str(data[key])
    return Policy(**data, policy_version=hashlib.sha256(raw).hexdigest()[:16])


class Price(Model):
    input: Money
    output: Money
    cache_read: Money | None = None
    cache_write: Money | None = None


def load_price(settings: Settings) -> Price:
    """An unpriced model is an error: without a price the cost guard would be blind."""
    prices = yaml.safe_load(settings.pricing_file.read_text()) or {}
    if settings.model in prices:
        return Price(**prices[settings.model])
    per_in, per_out = _env("APEX_PRICE_INPUT_PER_MTOK"), _env("APEX_PRICE_OUTPUT_PER_MTOK")
    if per_in and per_out:
        return Price(input=per_in, output=per_out)
    raise ConfigError(
        f"No price for model {settings.model!r}. Add it to {settings.pricing_file} or set "
        "APEX_PRICE_INPUT_PER_MTOK and APEX_PRICE_OUTPUT_PER_MTOK."
    )
