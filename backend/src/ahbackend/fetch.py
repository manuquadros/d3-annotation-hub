"""Fetch article metadata and full text from NCBI and Crossref."""

from __future__ import annotations

from html.parser import HTMLParser
from urllib.parse import quote

import httpx
from apiadapters.ncbi import NCBIAdapter
from d3textdb.schema import Reference
from pydantic import BaseModel, ConfigDict, Field
from xmlparser import ArticleMeta, parse_jats_article, parse_pubmed_article

_CROSSREF_WORK_URL = "https://api.crossref.org/works/{doi}"

# Long enough for a slow day at Crossref, short enough that a PDF import does
# not sit on the worker's single GPU slot waiting for bibliographic data it
# can do without.
_CROSSREF_TIMEOUT = 10.0


def fetch_reference_from_ncbi(
    pubmed_id: int, adapter: NCBIAdapter | None = None
) -> Reference | None:
    """Fetch a full Reference from PubMed Central for the given PubMed ID.

    Returns None if the article has no PMC record.

    :param adapter: Reused across a batch of calls so its ``httpx.Client``
        connection pool and rate-limiter state span the whole batch instead
        of resetting per identifier. A fresh one is built when omitted, for
        standalone callers.
    :raises httpx.HTTPError: The request failed.
    """
    if adapter is None:
        adapter = NCBIAdapter()

    ids = adapter.article_ids(str(pubmed_id))
    pmc_str = ids.get("pmc") or ids.get("PMC")

    if pmc_str:
        pmc_str = pmc_str.upper().lstrip("PMC")
        record = parse_jats_article(adapter.pmc_record(pmc_str))
    else:
        record = parse_pubmed_article(adapter.pubmed_record(str(pubmed_id)))

    meta = record.meta or ArticleMeta()

    return Reference(
        pubmed_id=pubmed_id,
        pmc_id=int(pmc_str) if pmc_str else None,
        title=meta.title,
        authors=meta.authors,
        journal=meta.journal,
        volume=meta.volume,
        number=meta.number,
        pages=meta.pages,
        year=meta.year,
        abstract=record.abstract,
        body=record.body,
    )


class _PlainText(HTMLParser):
    """Collect the text of a Crossref field, dropping the markup it carries.

    Crossref stores titles as the publisher filed them, so a species name
    arrives as ``<i>Corynebacterium glutamicum</i>`` and a formula as
    ``H<sub>2</sub>O``. The fields this fills are read as plain text — a queue
    label, an article heading — where the tags would show verbatim.

    ``HTMLParser`` rather than a regular expression because it resolves
    character references in the same pass and cannot mistake a literal ``<``
    in a title for the start of a tag.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self._parts.append(data)

    def text(self) -> str:
        self.close()
        return "".join(self._parts).strip()


def _plain(markup: str) -> str:
    """Render one Crossref field as the plain text the database stores."""
    parser = _PlainText()
    parser.feed(markup)
    return parser.text()


class _CrossrefDate(BaseModel):
    """A Crossref date, which carries as much of it as the publisher filed."""

    date_parts: list[list[int | None]] = Field(
        default_factory=list, alias="date-parts"
    )


class _CrossrefAuthor(BaseModel):
    """A contributor: a person with a family name, or an organisation."""

    family: str = ""
    given: str = ""
    name: str = ""


class _CrossrefWork(BaseModel):
    """The fields of a Crossref work record this application reads.

    Every one defaults: Crossref omits what a publisher never deposited, and a
    record missing an issue or a page range is ordinary rather than malformed.
    Unknown fields are ignored, so a schema that grows does not break imports.
    """

    model_config = ConfigDict(populate_by_name=True)

    title: list[str] = Field(default_factory=list)
    container_title: list[str] = Field(
        default_factory=list, alias="container-title"
    )
    volume: str = ""
    issue: str = ""
    page: str = ""
    author: list[_CrossrefAuthor] = Field(default_factory=list)
    issued: _CrossrefDate = Field(default_factory=_CrossrefDate)
    published_print: _CrossrefDate = Field(
        default_factory=_CrossrefDate, alias="published-print"
    )
    published_online: _CrossrefDate = Field(
        default_factory=_CrossrefDate, alias="published-online"
    )

    def year(self) -> int:
        """The publication year, or 0 when the record carries no date.

        ``issued`` is the earliest date Crossref knows and is what a citation
        should carry; the print and online dates stand in for the records that
        leave it out.
        """
        for date in (self.issued, self.published_print, self.published_online):
            for part in date.date_parts:
                if part and part[0] is not None:
                    return part[0]
        return 0

    def byline(self) -> str:
        """Contributors in the ``"Family, Given; …"`` form a citation reads.

        The separator and the order are what :func:`ahbackend.utils.
        cse_citation` parses back out to build the queue's citation key.
        """
        names = []
        for author in self.author:
            if author.family and author.given:
                names.append(f"{author.family}, {author.given}")
            else:
                names.append(author.family or author.given or author.name)
        return "; ".join(name for name in names if name)


def fetch_metadata_from_doi(doi: str) -> ArticleMeta | None:
    """Read the bibliographic record Crossref holds for ``doi``.

    Crossref rather than PubMed because a DOI is what it is keyed on: reaching
    PubMed would take a search to turn the DOI into a PMID first, and would
    find nothing at all for an article PubMed does not index.

    :return: The record, or ``None`` when Crossref has no work under that DOI.
    :raises httpx.HTTPError: The request failed.
    :raises ValueError: The response was not a Crossref work record.
    """
    response = httpx.get(
        _CROSSREF_WORK_URL.format(doi=quote(doi, safe="/")),
        timeout=_CROSSREF_TIMEOUT,
        follow_redirects=True,
    )
    if response.status_code == httpx.codes.NOT_FOUND:
        return None
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or "message" not in payload:
        raise ValueError(
            f"the response for DOI {doi} is not a Crossref work record"
        )
    work = _CrossrefWork.model_validate(payload["message"])
    return ArticleMeta(
        title=_plain(work.title[0]) if work.title else "",
        authors=work.byline(),
        journal=(
            _plain(work.container_title[0]) if work.container_title else ""
        ),
        volume=work.volume,
        number=work.issue or None,
        pages=work.page,
        year=work.year(),
    )
