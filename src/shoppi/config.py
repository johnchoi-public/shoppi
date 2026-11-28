"""Application settings, loaded from environment variables / a local .env file.

Every variable is prefixed with SHOPPI_ (see .env.example).

The schema owner's database URL is deliberately *not* a setting: the web app
must never hold it (the owner is exempt from row-level security). Migrations
and backups read it through `owner_database_url()`.
"""

import os
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# Where the owner URL lives in a deployment: a file the web service cannot read
# (deploy/shoppi.service hides it). scripts/split_env.sh moves it there from .env.
MIGRATE_ENV_FILE = ".env.migrate"
_DEV_OWNER_URL = "postgresql+psycopg://shoppi_owner:shoppi_owner_dev@localhost:5432/shoppi"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SHOPPI_", env_file=".env", extra="ignore")

    # --- Database (Postgres + pgvector) ---
    # The web app connects as a non-owner role so row-level security applies to it.
    database_url: str = "postgresql+psycopg://shoppi_app:shoppi_app_dev@localhost:5432/shoppi"

    # --- Web ---
    # Public origin of the app; used to build OAuth redirect URLs and intake links.
    base_url: str = "http://localhost:8000"
    session_days: int = 14
    # Set true when served over HTTPS so the session cookie is marked Secure.
    cookie_secure: bool = False
    # Who may put the app in a frame (the CSP frame-ancestors value). 'none' stops
    # clickjacking; only loosen it for a preview pane you trust, e.g. "'self' http://localhost:*".
    frame_ancestors: str = "'none'"

    # --- Accounts ---
    # Open self-registration: anyone who can reach the app may create a shop. Off by
    # default; the very first account can always be created (an empty server would
    # otherwise be unusable). scripts/create_shop.py adds a shop without opening it.
    allow_signup: bool = False
    # Password hashing cost: scrypt N = 2**password_log_n (r=8, p=1). 17 is ~128 MB
    # and a few hundred ms per sign-in. Raising it upgrades hashes at the next sign-in.
    password_log_n: int = 17

    # --- Outgoing email (optional) ---
    # With SMTP configured, signing up needs the emailed link to be opened before the
    # account exists, and "forgot password" emails a one-time reset link. Without it,
    # sign-up is immediate and resets are done with scripts/reset_password.py.
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_from: str | None = None  # e.g. "Shoppi <shoppi@example.com>"
    smtp_security: str = "starttls"  # starttls | ssl | none

    # Fernet key used to encrypt integration credentials (OAuth tokens, API keys).
    # Generate with: python -m shoppi.integrations.credentials
    token_key: str | None = None

    # --- Google OAuth "Web application" client (optional) ---
    # Enables "Sign in with Google" and the Google Calendar integration.
    google_client_id: str | None = None
    google_client_secret: str | None = None

    # --- Chat model (any LangChain-supported provider) ---
    # `llm_provider` is a name understood by langchain's init_chat_model
    # ("ollama", "openai", "anthropic", ...). The model name is provider-specific.
    # For a vLLM / OpenAI-compatible server: provider "openai" + llm_base_url.
    llm_provider: str = "ollama"
    llm_model: str = "nemotron-3.5-lightning"
    llm_base_url: str | None = None  # None = provider default (Ollama: localhost:11434)
    llm_temperature: float = 0.0  # tool calling is more reliable when deterministic
    # Context window cap in tokens (Ollama only). Leave unset for other providers.
    llm_num_ctx: int | None = None
    # Assistant conversations (which contain tool results, i.e. shop data) are deleted
    # after this many days without a new message. 0 keeps them for ever.
    chat_retention_days: int = 90

    # --- Embeddings for the knowledge store (also provider-agnostic) ---
    embedding_provider: str = "ollama"  # "ollama" | "huggingface"
    embedding_model: str = "nomic-embed-text"
    embedding_base_url: str | None = None
    # Width of the pgvector column. It is fixed per deployment: changing the
    # embedding model to one with a different width needs a re-embed migration.
    embedding_dim: int = 768

    # Where uploaded documents are kept on disk (per-shop subfolders).
    upload_dir: Path = Path("data/uploads")

    # --- Outbound integrations ---
    vin_decoder_url: str = "https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVinValues/{vin}?format=json"
    http_timeout_s: float = 8.0


@lru_cache
def get_settings() -> Settings:
    return Settings()


def _read_env_file(path: Path, key: str) -> str | None:
    """One value from a dotenv file, parsed exactly as the settings above parse .env."""
    from dotenv import dotenv_values

    if not path.is_file():
        return None
    return dotenv_values(path).get(key) or None


def owner_database_url() -> str:
    """The schema owner's URL, for migrations and backups only.

    Looked up in: the environment, then .env.migrate, then .env (where older
    setups keep it), then the local-development default.
    """
    key = "SHOPPI_DATABASE_OWNER_URL"
    return (os.environ.get(key) or _read_env_file(Path(MIGRATE_ENV_FILE), key)
            or _read_env_file(Path(".env"), key) or _DEV_OWNER_URL)
