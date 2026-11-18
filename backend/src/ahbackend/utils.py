def cse_citation(authors: str, year: int) -> str:
    """Build a CSE-style citation key from semicolon-separated authors and year.

    Authors are expected in "LastName, GivenName" format separated by "; ".
    ``year`` is a non-nullable column, so a reference with no year carries the
    placeholder 0 (see ``formatYear`` on the frontend); that placeholder is
    dropped rather than printed as a literal "0".
    """
    parts = [a.strip() for a in authors.split(";") if a.strip()]
    last_names = [p.split(",")[0].strip() for p in parts]
    year_part = str(year) if year else ""
    if not last_names:
        return year_part
    if len(last_names) == 1:
        author_part = last_names[0]
    elif len(last_names) == 2:
        author_part = f"{last_names[0]} & {last_names[1]}"
    else:
        author_part = f"{last_names[0]} et al."
    return " ".join(part for part in (author_part, year_part) if part)


def persisted_id(pk: int | None) -> int:
    """Unwrap the primary key of a row that came out of the database.

    SQLModel declares autoincrement primary keys ``int | None`` to describe the
    pre-INSERT state; a row read back from a query always carries one.
    """
    if pk is None:
        raise RuntimeError("row read from the database has no primary key")
    return pk
