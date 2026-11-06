# Backend

The backend is a [FastAPI](https://fastapi.tiangolo.com/) application written in Python 3.13, managed with `pdm`.

## Structure

| Module | Description |
|---|---|
| `ahbackend.api.api` | FastAPI app, CORS config, route definitions |
| `ahbackend.users.users` | JWT authentication, login/logout, password management |
| `ahbackend.db.queries` | Read paths over the `d3textdb` library |
| `ahbackend.db.operations` | Write paths over the `d3textdb` library |
| `ahbackend.config` | Loads `config.toml` and SSH keys at import time |
| `ahbackend.pdf_worker` | Background process that parses queued PDFs; run with `pdm run worker` |

## Configuration

The backend requires a `config.toml` in the working directory (`backend/`):

```toml
[authentication]
access_token_expire_minutes = 15
algorithm = "EdDSA"
D3HUB_PKPATH = "~/.ssh/d3annotation"
cookie_secure = false  # set true in production (HTTPS only)

[pdf_import]
vllm_url = "http://gpu-host:8000/v1"  # the OCR server; no default
staging_dir = "pdf_staging"  # where uploaded PDFs wait for the ingest worker
asset_dir = "pdf_assets"     # where the figures cut out of them are kept
```

`vllm_url` is the OpenAI-compatible endpoint root of the vLLM server that reads
the PDFs. Only `ahbackend.pdf_worker` uses it, and it has no default: the
worker exits at start-up naming this setting when it is unset, while the API
and the test suite start as usual without it.

`staging_dir` may be relative (resolved against the working directory) or
absolute, and is created on first upload. Uploaded files stay there until the
worker has parsed them, so the directory must be persistent and have room for
the batches managers upload.

`asset_dir` holds the figure images the worker cuts out of each parsed PDF,
one sub-directory per source file. The stored article links them rather than
embedding them, so an article whose images are gone renders without them.
Both the worker and the API must be pointed at the same directory: the worker
writes it and the API serves from it.

It also requires an Ed25519 key pair for signing tokens: the private key at
the path given by `D3HUB_PKPATH` (the environment variable of the same name
overrides the config value), and the matching public key at
`src/ahbackend/config/d3annotation.pub`. Both are read at import time, so the
application will not start without them.

## Commands

```bash
# Install dependencies
pdm install

# Development server
pdm run dev

# Lint
pdm run lint

# Format (ruff format)
pdm run fmt

# Run the tests
pdm run test
```
