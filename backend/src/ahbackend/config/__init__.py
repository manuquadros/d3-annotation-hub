"""Load configuration files and set global variables."""

import os
import pathlib

import tomlkit
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

CONFIG_DIR = pathlib.Path(__file__).parent

with pathlib.Path("config.toml").open(mode="r") as cfg:
    config = tomlkit.load(cfg)
    ALGORITHM = config.value["authentication"]["algorithm"]
    ACCESS_TOKEN_EXPIRE_MINUTES = config.value["authentication"][
        "access_token_expire_minutes"
    ]
    COOKIE_SECURE: bool = config.value["authentication"].get(
        "cookie_secure", False
    )
    # slowapi rate-limit strings (per client IP). Tunable without a code change.
    LOGIN_RATE_LIMIT: str = config.value["authentication"].get(
        "login_rate_limit", "10/minute"
    )
    CHANGE_PASSWORD_RATE_LIMIT: str = config.value["authentication"].get(
        "change_password_rate_limit", "10/minute"
    )
    PK_PATH: str | None = config.value["authentication"].get(
        "D3HUB_PKPATH"
    ) or os.getenv("D3HUB_PKPATH")
    # Uploaded PDFs outlive the request that staged them — the ingest worker
    # reads them back later — so they cannot go to a temp file. Resolved here
    # because the path is written into a job row that a *different* process,
    # with its own working directory, reads back: a relative one would send
    # the worker looking somewhere the API never wrote.
    PDF_STAGING_DIR: pathlib.Path = (
        pathlib.Path(
            config.value.get("pdf_import", {}).get("staging_dir", "pdf_staging")
        )
        .expanduser()
        .resolve()
    )
    # Figure crops carved out of a parsed PDF. Written by the worker and read
    # back by the API, which serves them, so — like the staging directory —
    # it is resolved here rather than left to whichever process got there
    # first and whatever working directory it was started in.
    PDF_ASSET_DIR: pathlib.Path = (
        pathlib.Path(
            config.value.get("pdf_import", {}).get("asset_dir", "pdf_assets")
        )
        .expanduser()
        .resolve()
    )
    # Optional at import because the API and the test suite load this module
    # with no OCR server in reach; the worker refuses to start without it.
    VLLM_URL: str | None = config.value.get("pdf_import", {}).get("vllm_url")
    # Overrides where the annotation database lives on disk. Left unset,
    # ahbackend.db._annodb falls back to its historical in-package path, so
    # existing installs keep working unchanged.
    _db_path = config.value.get("database", {}).get("path")
    DB_PATH: pathlib.Path | None = (
        pathlib.Path(_db_path).expanduser().resolve()
        if _db_path is not None
        else None
    )

if PK_PATH is None:
    raise RuntimeError(
        "Please set D3HUB_PKPATH as an environment variable or as a field in "
        "the authentication table in config.toml"
    )
with pathlib.Path(PK_PATH).expanduser().open(mode="rb") as sec:
    private_key_bytes = sec.read()
    _private_key = serialization.load_ssh_private_key(
        private_key_bytes, password=None
    )

with (CONFIG_DIR / "d3annotation.pub").open(mode="rb") as pubkey_file:
    public_key_bytes = pubkey_file.read()
    _public_key = serialization.load_ssh_public_key(public_key_bytes)

# The keys are loaded from whatever the deployment points at, so the key type
# the EdDSA algorithm needs is checked here rather than assumed at every
# sign/verify call site.
if not isinstance(_private_key, Ed25519PrivateKey) or not isinstance(
    _public_key, Ed25519PublicKey
):
    raise RuntimeError(
        f"{ALGORITHM} needs an Ed25519 keypair; got "
        f"{type(_private_key).__name__} / {type(_public_key).__name__}"
    )

PRIVATE_KEY: Ed25519PrivateKey = _private_key
PUBLIC_KEY: Ed25519PublicKey = _public_key
