"""Per-organisation settings and encrypted API keys."""

import base64
import hashlib
from dataclasses import replace
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from devpilot.config import DEFAULT_MODELS, ConfigError, Settings
from devpilot.db import Database
from devpilot.db.models import Credential, Organisation

CREDENTIAL_FIELDS = {
    "anthropic": "anthropic_api_key",
    "gemini": "google_api_key",
    "github": "github_token",
}
MIN_SECRET_KEY = 32


class OrgSettings(BaseModel):
    """What an organisation may choose. Limits can only be lowered below the server's own."""

    model_config = ConfigDict(extra="forbid")

    provider: str | None = Field(default=None, pattern="^(anthropic|gemini|ollama)$")
    model: str | None = Field(default=None, max_length=120, pattern=r"^[\w.:/-]+$")
    effort: str | None = Field(default=None, pattern="^(low|medium|high|xhigh|max)$")
    embedding_provider: str | None = Field(
        default=None, pattern="^(hash|ollama|gemini|sentence-transformers)$"
    )
    max_steps: int | None = Field(default=None, ge=1, le=500)
    max_cost_usd: float | None = Field(default=None, gt=0, le=1_000)
    max_tokens: int | None = Field(default=None, ge=1_000)
    max_repair_iterations: int | None = Field(default=None, ge=0, le=10)
    command_timeout: int | None = Field(default=None, ge=5, le=3_600)
    require_plan_approval: bool | None = None
    generate_tests: bool | None = None
    sandbox_install_deps: bool | None = None


CAPPED = ("max_steps", "max_cost_usd", "max_tokens", "max_repair_iterations", "command_timeout")


class CredentialVault:
    """Encrypts credentials with a key derived from DEVPILOT_SECRET_KEY."""

    def __init__(self, database: Database, settings: Settings) -> None:
        self.database = database
        self.settings = settings
        self._fernet: Fernet | None = None
        if settings.secret_key:
            if len(settings.secret_key) < MIN_SECRET_KEY:
                raise ConfigError(
                    f"DEVPILOT_SECRET_KEY must be at least {MIN_SECRET_KEY} characters. Create one "
                    'with: python -c "import secrets; print(secrets.token_urlsafe(48))"'
                )
            digest = hashlib.sha256(b"devpilot-credentials\0" + settings.secret_key.encode())
            self._fernet = Fernet(base64.urlsafe_b64encode(digest.digest()))

    @property
    def enabled(self) -> bool:
        return self._fernet is not None

    def _require(self) -> Fernet:
        if self._fernet is None:
            raise ConfigError("Storing API keys needs DEVPILOT_SECRET_KEY on the server.")
        return self._fernet

    def store(self, org_id: str, name: str, value: str) -> None:
        if name not in CREDENTIAL_FIELDS:
            raise ValueError(f"Unknown credential: {name}")
        # The owner is encrypted along with the value, so a row copied to another org is useless.
        ciphertext = self._require().encrypt(f"{org_id}\0{name}\0{value}".encode()).decode()
        with self.database.session() as session:
            row = session.get(Credential, (org_id, name)) or Credential(org_id=org_id, name=name)
            row.ciphertext = ciphertext
            session.add(row)

    def delete(self, org_id: str, name: str) -> bool:
        with self.database.session() as session:
            row = session.get(Credential, (org_id, name))
            if row is None:
                return False
            session.delete(row)
        return True

    def load(self, org_id: str) -> dict[str, str]:
        with self.database.session() as session:
            rows = list(session.scalars(select(Credential).where(Credential.org_id == org_id)))
        values: dict[str, str] = {}
        for row in rows:
            try:
                text = self._require().decrypt(row.ciphertext.encode()).decode()
            except InvalidToken as exc:
                raise ConfigError(
                    f"The stored {row.name} key can't be decrypted; DEVPILOT_SECRET_KEY changed. "
                    "Enter the key again."
                ) from exc
            owner, name, value = text.split("\0", 2)
            if (owner, name) == (org_id, row.name):
                values[row.name] = value
        return values

    def status(self, org_id: str) -> dict[str, Any]:
        """Which keys exist, never their values."""
        with self.database.session() as session:
            organisation = session.get_one(Organisation, org_id)
            stored = set(
                session.scalars(select(Credential.name).where(Credential.org_id == org_id))
            )
        return {
            name: "organisation"
            if name in stored
            else "server"
            if organisation.is_default and getattr(self.settings, field)
            else None
            for name, field in CREDENTIAL_FIELDS.items()
        }

    def settings_for(self, org_id: str) -> Settings:
        """Server settings with the organisation's choices and keys applied.

        Only the default organisation falls back to the keys in the server's environment. Other
        organisations would otherwise spend the server owner's money and read their repositories.
        """
        with self.database.session() as session:
            organisation = session.get_one(Organisation, org_id)
        choices = OrgSettings.model_validate(organisation.settings).model_dump(exclude_none=True)
        for name in CAPPED:
            if name in choices:
                choices[name] = min(choices[name], getattr(self.settings, name))
        provider = choices.get("provider", self.settings.provider)
        if provider != self.settings.provider:
            choices.setdefault("model", DEFAULT_MODELS[provider])
        stored = self.load(org_id)
        keys: dict[str, Any] = {
            field: stored.get(name)
            or (getattr(self.settings, field) if organisation.is_default else None)
            for name, field in CREDENTIAL_FIELDS.items()
        }
        if not organisation.is_default:
            choices["fallback_provider"] = None
        return replace(self.settings, **choices, **keys)
