from pathlib import Path

from d3textdb import D3TextDB

from ahbackend import config

# SQLite opens the file by path, so this package can only ever be an unzipped
# directory on disk — resolve it as one rather than as a Traversable.
# ``DB_PATH`` overrides this from the ``[database]`` table in config.toml;
# unset, this stays the historical in-package default.
db_path = config.DB_PATH or Path(__file__).parent / "database.db"
annodb = D3TextDB(db_path, echo=False)
