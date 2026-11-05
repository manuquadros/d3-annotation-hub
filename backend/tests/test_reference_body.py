"""How ``GET /reference/`` renders a body of each stored markup format.

Shared fixtures (``db``, ``client``, ``login``) live in ``conftest.py``; the
``db`` fixture stubs ``transform_article`` to the identity, so a body that
went through the XSL is recognisable here by the article envelope wrapped
around it.
"""

import pytest
from d3textdb.schema import BodyFormat, Reference
from d3textdb.schema import User as DbUser
from xmlparser import XMLSyntaxError

import ahbackend.api.api as api_module

_EMAIL = "bodyfmt@test.example"
_PASSWORD = "hunter2-test"
_PMID = 88888888
_HTML_BODY = '<div class="page"><p>Recovered from a PDF.</p></div>'
_JATS_BODY = "<body><sec><p>From PubMed Central.</p></sec></body>"
_HTML_ABSTRACT = "<p>Recovered from the PDF's front page.</p>"


def _exploding_transform(_: str) -> str:
    """Stand in for the XSL, which rejects anything that is not XML."""
    raise XMLSyntaxError("not well-formed", None, 1, 1)


@pytest.fixture()
def ctx(db, client):
    """Return a factory storing one reference with the given body/format."""

    user_id = db.create_user(DbUser(email=_EMAIL), _PASSWORD)
    project_id = db.create_project("Body Format Project", required_annotators=1)
    db.add_project_member(project_id, user_id, "annotator")

    def _store(
        body: str, body_format: BodyFormat, abstract: str | None = None
    ) -> int:
        ref_id = db.store_reference(
            Reference(
                pubmed_id=_PMID,
                authors="Doe J",
                title="Body format article",
                journal="Test Journal",
                volume="1",
                pages="1-10",
                year=2024,
                abstract=abstract,
                body=body,
                body_format=body_format,
            )
        )
        db.add_reference_to_project(project_id, ref_id)
        return project_id

    return client, _store


def _fetch(client, auth: dict[str, str], project_id: int):
    return client.get(
        f"/reference/?ref_identifier={_PMID}&project_id={project_id}",
        headers=auth,
    )


def test_html_body_is_served_unchanged(ctx, login, monkeypatch):
    """An HTML body is display-ready and must not reach the JATS transform."""
    client, store = ctx
    project_id = store(_HTML_BODY, BodyFormat.html)
    monkeypatch.setattr(api_module, "transform_article", _exploding_transform)

    r = _fetch(client, login(_EMAIL, _PASSWORD), project_id)

    assert r.status_code == 200, r.text
    assert r.json()["reference"]["body"] == _HTML_BODY


def test_jats_body_still_goes_through_the_transform(ctx, login):
    client, store = ctx
    project_id = store(_JATS_BODY, BodyFormat.jats)

    r = _fetch(client, login(_EMAIL, _PASSWORD), project_id)

    assert r.status_code == 200, r.text
    body = r.json()["reference"]["body"]
    assert body.startswith("<article>")
    assert _JATS_BODY in body


def test_unparseable_jats_body_is_reported_not_blanked(ctx, login, monkeypatch):
    """A body the XSL rejects has to surface; a blank article is no signal."""
    client, store = ctx
    project_id = store(_JATS_BODY, BodyFormat.jats)
    monkeypatch.setattr(api_module, "transform_article", _exploding_transform)

    r = _fetch(client, login(_EMAIL, _PASSWORD), project_id)

    assert r.status_code == 422, r.text


def test_html_abstract_is_served_unchanged(ctx, login, monkeypatch):
    """``body_format`` covers the abstract too.

    The XSL returns something unusable for markup it was not written for
    without raising, so an HTML abstract put through it reaches the annotator
    mangled and with nothing to say so.
    """
    client, store = ctx
    project_id = store(_HTML_BODY, BodyFormat.html, abstract=_HTML_ABSTRACT)
    monkeypatch.setattr(
        api_module, "transform_article", lambda _: "<p>mangled</p>"
    )

    r = _fetch(client, login(_EMAIL, _PASSWORD), project_id)

    assert r.status_code == 200, r.text
    assert r.json()["reference"]["abstract"] == _HTML_ABSTRACT
