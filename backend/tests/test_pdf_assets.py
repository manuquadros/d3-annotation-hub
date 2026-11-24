"""Figure crops from a parsed PDF: how they are written and who may read them.

The crops leave ``Reference.body`` as a served path rather than an inline
base64 blob, and the route that serves them is gated like the article they
belong to. No vLLM is contacted: the parse is faked in the worker's own
namespace, as in ``test_pdf_worker.py``. Shared ``db``/``client``/``login``/
``make_user``/``make_project`` fixtures live in ``conftest.py``.
"""

import shutil

import pytest
from d3textdb.schema import Reference
from manuscribe import ParsedDocument
from sqlmodel import Session
from test_pdf_worker import _FakeOcr

import ahbackend.api.api as api_module
from ahbackend import pdf_worker
from ahbackend.db import operations, queries

_SHA = "b" * 64
_PNG = b"\x89PNG\r\n\x1a\n" + b"crop"
_MEMBER = ("member@assets.example", "member-secret")
_OUTSIDER = ("outsider@assets.example", "outsider-secret")


def _document(src: str) -> ParsedDocument:
    """A parsed document whose body holds one figure pointing at ``src``."""
    html = (
        '<!DOCTYPE html>\n<html lang="en">\n<head>\n<title>T</title>\n'
        "</head>\n<body>\n<header>\n  <h1>T</h1>\n</header>\n"
        f'<div class="body">\n<figure><img src="{src}" alt=""></figure>\n'
        "</div>\n</body>\n</html>"
    )
    return ParsedDocument(html=html, title="T", byline="Doe, J.", doi=None)


def _parse_one_figure(
    pdf_path, *, ocr=None, encode_image=None, on_page_done=None
):
    """A fake parse that pushes one crop through whatever sink it is given.

    Falls back to manuscribe's own default when handed none, so a body still
    carrying base64 is what a worker that never wired the sink up produces.
    """
    src = (
        encode_image(_PNG, "image/png")
        if encode_image is not None
        else "data:image/png;base64,iVBORw0KGgo="
    )
    return _document(src)


def _stored_body(db, project_id: int) -> str:
    job, _ = queries.list_pdf_jobs_for_project(project_id)[0]
    with Session(db.engine) as session:
        ref = session.get(Reference, job.reference_id)
    assert ref is not None and ref.body is not None
    return ref.body


class TestTheSink:
    def test_a_crop_is_written_under_the_hash_and_served_by_path(
        self, tmp_path
    ):
        """A path, never a data URI: the body is stored and re-sent forever."""
        src = pdf_worker.asset_sink(tmp_path, _SHA)(_PNG, "image/png")

        assert src == f"/api/pdf-assets/{_SHA}/001.png"
        assert (tmp_path / _SHA / "001.png").read_bytes() == _PNG

    def test_a_re_parse_drops_the_previous_attempts_surplus_crops(
        self, tmp_path
    ):
        """The counter restarts, so the surplus would never be referenced."""
        first = pdf_worker.asset_sink(tmp_path, _SHA)
        first(_PNG, "image/png")
        first(_PNG, "image/png")

        pdf_worker.asset_sink(tmp_path, _SHA)(_PNG, "image/png")

        assert sorted(p.name for p in (tmp_path / _SHA).iterdir()) == [
            "001.png"
        ]


class TestTheWorkerWiring:
    def test_the_stored_body_links_the_crop_instead_of_inlining_it(
        self, db, make_project, tmp_path, monkeypatch
    ):
        project_id = make_project()
        operations.enqueue_pdf_job(_SHA, "/staged/a.pdf", project_id)
        # The worker opens the staged file named after the job's hash, not
        # whatever path the row was enqueued with.
        monkeypatch.setattr(pdf_worker, "PDF_STAGING_DIR", tmp_path)
        (tmp_path / f"{_SHA}.pdf").write_bytes(b"%PDF-1.7\n")
        monkeypatch.setattr(
            pdf_worker, "lightonocr_pdf_to_document", _parse_one_figure
        )

        assert pdf_worker.run_once(_FakeOcr(), tmp_path)

        body = _stored_body(db, project_id)
        assert f'src="/api/pdf-assets/{_SHA}/001.png"' in body
        assert "data:" not in body


@pytest.fixture()
def assets(tmp_path, monkeypatch):
    """Point the asset route at a throwaway directory holding one crop."""
    monkeypatch.setattr(api_module, "PDF_ASSET_DIR", tmp_path)
    (tmp_path / _SHA).mkdir()
    (tmp_path / _SHA / "001.png").write_bytes(_PNG)
    return tmp_path


@pytest.fixture()
def subscribed(db, make_user, make_project, assets):
    """A project subscribed to the job, with a member and a non-member."""
    member_auth = make_user(*_MEMBER)
    outsider_auth = make_user(*_OUTSIDER)
    project_id = make_project("Assets", required_annotators=1)
    db.add_project_member(
        project_id, db.get_user(_MEMBER[0]).user_id, "annotator"
    )
    operations.enqueue_pdf_job(_SHA, "/staged/a.pdf", project_id)
    return member_auth, outsider_auth


class TestServingACrop:
    def test_a_member_of_a_subscribed_project_gets_the_png(
        self, subscribed, client
    ):
        member_auth, _ = subscribed

        r = client.get(f"/pdf-assets/{_SHA}/001.png", headers=member_auth)

        assert r.status_code == 200, r.text
        assert r.headers["content-type"] == "image/png"
        assert r.content == _PNG

    def test_a_user_outside_every_subscribed_project_is_refused(
        self, subscribed, client
    ):
        """Article figures are article content, not public files."""
        _, outsider_auth = subscribed

        r = client.get(f"/pdf-assets/{_SHA}/001.png", headers=outsider_auth)

        assert r.status_code == 403

    def test_an_unauthenticated_request_is_refused(
        self, subscribed, anon_client
    ):
        assert anon_client.get(f"/pdf-assets/{_SHA}/001.png").status_code == 401

    def test_a_project_that_added_the_article_by_doi_sees_its_figures(
        self, db, client, make_user, make_project, assets
    ):
        """DOI-only join, no PdfJobProject row: reading the body still lets
        the same project read the figures that body cites."""
        uploader = make_project("Uploader")
        reference_id = _parse_into(db, uploader)
        member_auth = make_user(*_MEMBER)
        doi_project = make_project("ByDoi")
        db.add_project_member(
            doi_project, db.get_user(_MEMBER[0]).user_id, "annotator"
        )
        operations.add_reference_to_project(doi_project, reference_id)

        r = client.get(f"/pdf-assets/{_SHA}/001.png", headers=member_auth)

        assert r.status_code == 200, r.text
        assert r.content == _PNG

    def test_a_crop_is_cacheable_by_the_reader_but_not_by_a_shared_cache(
        self, subscribed, client
    ):
        """Member-gated bytes: a proxy must not hand one reader's copy on."""
        member_auth, _ = subscribed

        r = client.get(f"/pdf-assets/{_SHA}/001.png", headers=member_auth)

        assert r.headers["cache-control"] == "private, max-age=604800"

    def test_a_revalidation_carrying_the_served_etag_sends_no_body(
        self, subscribed, client
    ):
        member_auth, _ = subscribed
        served = client.get(f"/pdf-assets/{_SHA}/001.png", headers=member_auth)

        r = client.get(
            f"/pdf-assets/{_SHA}/001.png",
            headers={**member_auth, "If-None-Match": served.headers["etag"]},
        )

        assert r.status_code == 304
        assert r.content == b""
        assert r.headers["cache-control"] == "private, max-age=604800"

    def test_an_etag_from_a_previous_parse_gets_the_current_crop(
        self, subscribed, client
    ):
        member_auth, _ = subscribed

        r = client.get(
            f"/pdf-assets/{_SHA}/001.png",
            headers={**member_auth, "If-None-Match": '"stale"'},
        )

        assert r.status_code == 200
        assert r.content == _PNG

    def test_only_names_the_sink_generates_are_served(
        self, subscribed, client, assets
    ):
        """The segment is a hash and a counter; nothing else reaches a path."""
        member_auth, _ = subscribed
        (assets / _SHA / "notes.png").write_bytes(b"not a crop")

        r = client.get(f"/pdf-assets/{_SHA}/notes.png", headers=member_auth)

        assert r.status_code == 404


_MANAGER = ("manager@assets.example", "manager-secret")


def _parse_into(db, *project_ids: int) -> int:
    """Queue one PDF for each project, parse it, and return the article."""
    for project_id in project_ids:
        job, _ = operations.enqueue_pdf_job(_SHA, "/staged/a.pdf", project_id)
    leased = operations.lease_next_pdf_job()
    reference_id = operations.store_reference(
        Reference(
            authors="Doe, J.",
            title="A parsed article",
            journal="",
            volume="",
            pages="",
            year=0,
        )
    )
    assert operations.complete_pdf_job(
        job.job_id, reference_id, leased.attempts
    )
    return reference_id


@pytest.fixture()
def imported(db, make_user, make_project, tmp_path, monkeypatch):
    """A parsed document with its staged PDF and its crops both on disk."""
    staging = tmp_path / "staging"
    assets = tmp_path / "assets"
    (staging).mkdir()
    (assets / _SHA).mkdir(parents=True)
    (staging / f"{_SHA}.pdf").write_bytes(b"%PDF-1.7\n")
    (assets / _SHA / "001.png").write_bytes(_PNG)
    monkeypatch.setattr(api_module, "PDF_STAGING_DIR", staging)
    monkeypatch.setattr(api_module, "PDF_ASSET_DIR", assets)
    return make_user(*_MANAGER, can_manage=True), staging, assets


class TestRemovingTheArticle:
    """Removing an imported article from the last project holding it takes
    the uploaded PDF and its figure crops with it."""

    def test_the_last_project_to_hold_it_takes_the_files_too(
        self, db, client, make_project, imported
    ):
        manager_auth, staging, assets = imported
        project_id = make_project()
        reference_id = _parse_into(db, project_id)

        r = client.delete(
            f"/projects/{project_id}/references/{reference_id}",
            headers=manager_auth,
        )

        assert r.status_code == 204, r.text
        assert not (staging / f"{_SHA}.pdf").exists()
        assert not (assets / _SHA).exists()

    def test_a_project_that_is_not_the_last_leaves_the_files_alone(
        self, db, client, make_project, imported
    ):
        """The remaining project still reads the article and its figures."""
        manager_auth, staging, assets = imported
        first, second = make_project("One"), make_project("Two")
        reference_id = _parse_into(db, first, second)

        r = client.delete(
            f"/projects/{first}/references/{reference_id}",
            headers=manager_auth,
        )

        assert r.status_code == 204, r.text
        assert (staging / f"{_SHA}.pdf").exists()
        assert (assets / _SHA / "001.png").exists()
        assert queries.get_project_reference_ids(second) == {reference_id}

    def test_an_article_no_pdf_produced_is_removed_as_before(
        self, db, client, make_project, imported
    ):
        """Every article fetched from PubMed: nothing on disk to take."""
        manager_auth, staging, assets = imported
        project_id = make_project()
        reference_id = operations.store_reference(
            Reference(
                pubmed_id=123,
                authors="Doe, J.",
                title="A fetched article",
                journal="J. Tests",
                volume="1",
                pages="1-2",
                year=2026,
            )
        )
        operations.add_reference_to_project(project_id, reference_id)

        r = client.delete(
            f"/projects/{project_id}/references/{reference_id}",
            headers=manager_auth,
        )

        assert r.status_code == 204, r.text
        assert queries.get_project_reference_ids(project_id) == set()
        assert (staging / f"{_SHA}.pdf").exists()
        assert (assets / _SHA).exists()

    def test_files_an_operator_already_swept_do_not_fail_the_removal(
        self, db, client, make_project, imported
    ):
        """Deletion is best-effort: gone is the state it is reaching for."""
        manager_auth, staging, assets = imported
        project_id = make_project()
        reference_id = _parse_into(db, project_id)
        (staging / f"{_SHA}.pdf").unlink()
        shutil.rmtree(assets / _SHA)

        r = client.delete(
            f"/projects/{project_id}/references/{reference_id}",
            headers=manager_auth,
        )

        assert r.status_code == 204, r.text
        assert queries.get_project_reference_ids(project_id) == set()

    def test_a_manager_of_an_unrelated_project_cannot_delete_it(
        self, db, client, make_user, make_project, imported
    ):
        """Reference ids are small integers, so a manager of a project that
        never held one could otherwise guess it and trigger the deletion
        side effect for a document their own project never had."""
        _, staging, assets = imported
        holder = make_project("Holder")
        reference_id = _parse_into(db, holder)
        outsider_project = make_project("Unrelated")
        outsider_auth = make_user(*_OUTSIDER)
        db.add_project_member(
            outsider_project, db.get_user(_OUTSIDER[0]).user_id, "manager"
        )

        r = client.delete(
            f"/projects/{outsider_project}/references/{reference_id}",
            headers=outsider_auth,
        )

        assert r.status_code == 404, r.text
        assert queries.get_project_reference_ids(holder) == {reference_id}
        assert (staging / f"{_SHA}.pdf").exists()
        assert (assets / _SHA / "001.png").exists()


class TestArchivingTheProject:
    """Archiving the last project holding an imported article takes the
    uploaded PDF and its figure crops with it, the same as removing the
    article one reference at a time."""

    def test_archiving_the_last_holder_takes_the_files_too(
        self, db, client, make_project, imported
    ):
        manager_auth, staging, assets = imported
        project_id = make_project()
        _parse_into(db, project_id)

        r = client.delete(f"/projects/{project_id}", headers=manager_auth)

        assert r.status_code == 204, r.text
        assert not (staging / f"{_SHA}.pdf").exists()
        assert not (assets / _SHA).exists()

    def test_archiving_one_of_two_holders_leaves_the_files_alone(
        self, db, client, make_project, imported
    ):
        """The remaining project still reads the article and its figures."""
        manager_auth, staging, assets = imported
        first, second = make_project("One"), make_project("Two")
        reference_id = _parse_into(db, first, second)

        r = client.delete(f"/projects/{first}", headers=manager_auth)

        assert r.status_code == 204, r.text
        assert (staging / f"{_SHA}.pdf").exists()
        assert (assets / _SHA / "001.png").exists()
        assert queries.get_project_reference_ids(second) == {reference_id}
