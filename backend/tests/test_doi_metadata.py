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

    def test_markup_in_a_title_is_stripped_to_plain_text(self, crossref):
        """A real record: the species name arrives italicised."""
        crossref(
            _respond(
                payload={
                    "message": {
                        "title": [
                            "Ketol-Acid Reductoisomerase from "
                            "<i>Corynebacterium glutamicum</i>"
                        ],
                        "container-title": ["J. <scp>Agric</scp>. Food Chem."],
                    }
                }
            )
        )

        meta = fetch.fetch_metadata_from_doi("10.1021/acs.jafc.9b03262")

        assert meta is not None
        assert meta.title == (
            "Ketol-Acid Reductoisomerase from Corynebacterium glutamicum"
        )
        assert meta.journal == "J. Agric. Food Chem."

    def test_an_escaped_character_survives_the_stripping(self, crossref):
        """A literal "<" reaches Crossref escaped and must not eat the rest."""
        crossref(
            _respond(payload={"message": {"title": ["Growth at T &lt; 4 K"]}})
        )

        meta = fetch.fetch_metadata_from_doi("10.1/x")

        assert meta is not None
        assert meta.title == "Growth at T < 4 K"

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
        title_text=title,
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

    def test_a_section_heading_read_as_the_title_is_replaced(self):
        """The defect this precedence exists for: two of four PDFs did this."""
        ref = pdf_worker.reference_from(
            _document("RESULTS AND DISCUSSION"), _META
        )

        assert ref.title == _TITLE

    def test_a_disagreement_over_the_title_is_logged(self, caplog):
        with caplog.at_level("WARNING"):
            pdf_worker.reference_from(_document("Materials and methods"), _META)

        assert "Materials and methods" in caplog.text
        assert "10.1/xyz" in caplog.text

    def test_wording_the_parse_lost_is_not_logged_as_a_disagreement(
        self, caplog
    ):
        """OCR dropping punctuation must not log on every import."""
        with caplog.at_level("WARNING"):
            pdf_worker.reference_from(_document(_TITLE.replace(".", "")), _META)

        assert caplog.text == ""

    def test_the_parsed_header_fills_what_the_record_leaves_empty(self):
        ref = pdf_worker.reference_from(
            _document(_TITLE), ArticleMeta(journal="IJSB", year=2018)
        )

        assert (ref.title, ref.authors) == (_TITLE, "")

    def test_a_document_with_no_record_keeps_its_columns_empty(self):
        ref = pdf_worker.reference_from(_document(_TITLE), None)

        assert (ref.journal, ref.volume, ref.pages, ref.year) == ("", "", "", 0)
        assert ref.title == _TITLE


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
