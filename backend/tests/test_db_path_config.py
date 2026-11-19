"""Regression test for the ``[database]`` config table.

``ahbackend.config`` and ``ahbackend.db._annodb`` resolve their settings from
``config.toml`` once, at import time, so honoring a *different* config value
needs a fresh interpreter rather than monkeypatching the already-imported
module. The default case is checked in-process instead: the test suite's own
``config.toml`` carries no ``[database]`` table, so the already-imported
``_annodb`` module is itself proof that an absent setting keeps the
historical in-package path.
"""

import os
import subprocess
import sys
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
)

import ahbackend.db._annodb as annodb_module

_BACKEND_SRC = Path(__file__).parents[1] / "src"
_D3TEXTDB_SRC = Path(__file__).parents[2] / "d3textdb" / "src"


def test_default_db_path_is_the_in_package_file() -> None:
    """With no ``[database]`` table, ``_annodb`` keeps its old hardcoded path."""
    assert annodb_module.db_path == (
        Path(annodb_module.__file__).parent / "database.db"
    )


def _run_with_config(database_table: str, cwd: Path) -> str:
    """Import ``ahbackend.db._annodb`` in a fresh interpreter under ``cwd``,
    whose ``config.toml`` carries the given ``[database]`` table text (or
    none), and return the resulting ``db_path``."""
    key_path = cwd / "throwaway_key"
    key_path.write_bytes(
        Ed25519PrivateKey.generate().private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.OpenSSH,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    key_path.chmod(0o600)
    (cwd / "config.toml").write_text(
        "[authentication]\n"
        "access_token_expire_minutes = 15\n"
        'algorithm = "EdDSA"\n'
        f'D3HUB_PKPATH = "{key_path}"\n'
        "cookie_secure = false\n"
        f"{database_table}"
    )
    env = {**os.environ, "PYTHONPATH": f"{_BACKEND_SRC}:{_D3TEXTDB_SRC}"}
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import ahbackend.db._annodb as m; print(m.db_path)",
        ],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def test_configured_db_path_overrides_the_default(tmp_path: Path) -> None:
    target = tmp_path / "custom" / "annotation-hub.db"
    target.parent.mkdir()
    resolved = _run_with_config(f'\n[database]\npath = "{target}"\n', tmp_path)
    assert resolved == str(target.resolve())


def test_unset_db_path_falls_back_in_a_fresh_interpreter(
    tmp_path: Path,
) -> None:
    resolved = _run_with_config("", tmp_path)
    assert resolved == str(_BACKEND_SRC / "ahbackend" / "db" / "database.db")
