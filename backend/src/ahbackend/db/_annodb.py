from pathlib import Path

from d3textdb import D3TextDB

# SQLite opens the file by path, so this package can only ever be an unzipped
# directory on disk — resolve it as one rather than as a Traversable.
db_path = Path(__file__).parent / "database.db"
annodb = D3TextDB(db_path, echo=False)
