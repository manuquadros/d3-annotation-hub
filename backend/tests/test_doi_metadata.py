"""The bibliographic record an imported PDF's DOI is filled in from.

The Crossref reader is exercised against canned payloads — no request leaves
the suite — and the mapping onto a stored reference is exercised through
``pdf_worker.reference_from``, which is pure. The worker's own loop is covered
in ``test_pdf_worker.py``.
"""

import httpx
import pytest
from manuscribe import ParsedDocument
from manuscribe.pipeline.assemble import _abstract_section, _document_shell
from xmlparser import ArticleMeta

from ahbackend import fetch, pdf_worker
from ahbackend.utils import cse_citation

_TITLE = "Lawsonibacter asaccharolyticus gen. nov., sp. nov."
_WORK = {
    "title": [_TITLE],
    "container-title": ["International Journal of Systematic Bacteriology"],
    "volume": "68",
    "issue": "6",
    "page": "2074-2081",
    "author": [
        {"given": "Mitsuo", "family": "Sakamoto"},
        {"given": "Takao", "family": "Iino"},
    ],
    "issued": {"date-parts": [[2018, 6, 1]]},
}


def _respond(
    status: int = 200, payload: object = None, url: str = "https://x/"
) -> httpx.Response:
    request = httpx.Request("GET", url)
    if payload is None:
        return httpx.Response(status, text="", request=request)
    return httpx.Response(status, json=payload, request=request)


@pytest.fixture()
def crossref(monkeypatch):
    """Answer the reader's one request with a canned response."""

    def answer(response: httpx.Response):
        monkeypatch.setattr(fetch.httpx, "get", lambda url, **kwargs: response)

    return answer


class TestFetchMetadataFromDoi:
    def test_a_work_record_becomes_article_metadata(self, crossref):
        crossref(_respond(payload={"message": _WORK}))

        meta = fetch.fetch_metadata_from_doi("10.1099/ijsem.0.002800")

        assert meta == ArticleMeta(
            title=_TITLE,
            authors="Sakamoto, Mitsuo; Iino, Takao",
            journal="International Journal of Systematic Bacteriology",
            volume="68",
            number="6",
            pages="2074-2081",
            year=2018,
        )

    def test_the_byline_is_spelled_the_way_the_citation_key_reads(
        self, crossref
    ):
        """The queue key is built by splitting on "; " and on the comma."""
        crossref(_respond(payload={"message": _WORK}))

        meta = fetch.fetch_metadata_from_doi("10.1/x")

        assert meta is not None
        assert cse_citation(meta.authors, meta.year) == "Sakamoto & Iino 2018"

    def test_an_organisation_contributor_keeps_its_name(self, crossref):
        crossref(
            _respond(
                payload={
                    "message": {"author": [{"name": "The Genome Consortium"}]}
                }
            )
        )

        meta = fetch.fetch_metadata_from_doi("10.1/x")

        assert meta is not None
        assert meta.authors == "The Genome Consortium"

    def test_the_print_date_stands_in_for_a_record_with_no_issued_date(
        self, crossref
    ):
        crossref(
            _respond(
                payload={
                    "message": {"published-print": {"date-parts": [[1999]]}}
                }
            )
        )

        meta = fetch.fetch_metadata_from_doi("10.1/x")

        assert meta is not None
        assert meta.year == 1999

    def test_a_record_with_no_date_at_all_reports_no_year(self, crossref):
        crossref(_respond(payload={"message": {"issued": {"date-parts": []}}}))

        meta = fetch.fetch_metadata_from_doi("10.1/x")

        assert meta is not None
        assert meta.year == 0

    def test_a_doi_crossref_does_not_know_yields_no_record(self, crossref):
        crossref(_respond(status=404))

        assert fetch.fetch_metadata_from_doi("10.1/nonesuch") is None

    def test_a_server_error_is_raised_not_swallowed(self, crossref):
        crossref(_respond(status=503))

        with pytest.raises(httpx.HTTPStatusError):
            fetch.fetch_metadata_from_doi("10.1/x")

    def test_a_response_that_is_not_a_work_record_is_rejected(self, crossref):
        crossref(_respond(payload={"status": "ok"}))

        with pytest.raises(ValueError, match="work record"):
            fetch.fetch_metadata_from_doi("10.1/x")


def _document(title: str, doi: str | None = "10.1/xyz") -> ParsedDocument:
    html = _document_shell(
        title_html=title,
        byline_html="",
        abstract=_abstract_section(["<p>Abstract.</p>"]),
        metadata="",
        body="<p>Body.</p>",
    )
    return ParsedDocument(html=html, title=title, byline="", doi=doi)


_META = ArticleMeta(
    title=_TITLE,
    authors="Sakamoto, Mitsuo",
    journal="IJSB",
    volume="68",
    number="6",
    pages="2074-2081",
    year=2018,
)


class TestReferenceFrom:
    def test_the_record_fills_the_fields_the_pdf_lacks(self):
        ref = pdf_worker.reference_from(_document(_TITLE), _META)

        assert (ref.journal, ref.volume, ref.number, ref.pages, ref.year) == (
            "IJSB",
            "68",
            "6",
            "2074-2081",
            2018,
        )

    def test_the_record_supplies_a_byline_the_parse_could_not_read(self):
        ref = pdf_worker.reference_from(_document(_TITLE), _META)

        assert ref.authors == "Sakamoto, Mitsuo"

    def test_the_parsed_title_wins_over_the_records(self):
        """The header was read off this document; the DOI is best-effort."""
        ref = pdf_worker.reference_from(
            _document(f"{_TITLE} (accepted manuscript)"), _META
        )

        assert ref.title == f"{_TITLE} (accepted manuscript)"

    def test_a_record_for_another_article_is_discarded(self):
        """A DOI picked out of the bibliography resolves to the wrong paper."""
        ref = pdf_worker.reference_from(
            _document("Nanometre-scale thermometry in a living cell"), _META
        )

        assert (ref.journal, ref.year, ref.authors) == ("", 0, "")

    def test_a_document_with_no_record_keeps_its_columns_empty(self):
        ref = pdf_worker.reference_from(_document(_TITLE), None)

        assert (ref.journal, ref.volume, ref.pages, ref.year) == ("", "", "", 0)


class TestTitlesAgree:
    def test_ocr_noise_does_not_break_the_match(self):
        assert pdf_worker.titles_agree(
            "Lawsonibacter asaccharolyticus gen. nov, sp. nov",
            "Lawsonibacter asaccharolyticus gen. nov., sp. nov.",
        )

    def test_case_alone_is_not_a_disagreement(self):
        assert pdf_worker.titles_agree(_TITLE, _TITLE.upper())

    def test_another_article_disagrees(self):
        assert not pdf_worker.titles_agree(_TITLE, "A study of enzyme kinetics")

    def test_an_unreadable_header_cannot_contradict_the_record(self):
        assert pdf_worker.titles_agree("", _TITLE)


class TestDoiMetadata:
    def test_a_document_with_no_doi_is_not_looked_up(self, monkeypatch):
        def fail(doi: str) -> ArticleMeta | None:
            raise AssertionError("looked up a DOI that does not exist")

        monkeypatch.setattr(pdf_worker, "fetch_metadata_from_doi", fail)

        assert pdf_worker.doi_metadata(None) is None

    def test_a_lookup_that_fails_costs_the_metadata_not_the_parse(
        self, monkeypatch, caplog
    ):
        def unreachable(doi: str) -> ArticleMeta | None:
            raise httpx.ConnectError("no route to host")

        monkeypatch.setattr(pdf_worker, "fetch_metadata_from_doi", unreachable)

        with caplog.at_level("WARNING"):
            assert pdf_worker.doi_metadata("10.1/x") is None

        assert "10.1/x" in caplog.text

    def test_a_malformed_response_costs_the_metadata_not_the_parse(
        self, monkeypatch
    ):
        def garbled(doi: str) -> ArticleMeta | None:
            raise ValueError("not a Crossref work record")

        monkeypatch.setattr(pdf_worker, "fetch_metadata_from_doi", garbled)

        assert pdf_worker.doi_metadata("10.1/x") is None
