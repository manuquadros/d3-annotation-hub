"""Integration tests for POST /projects/{id}/references.

Covers the two guards added against unbounded, serial, per-identifier NCBI
fetches: a cap on how many identifiers one request may carry, and reuse of a
single ``NCBIAdapter`` (one ``httpx.Client``, one rate-limiter) across a whole
batch instead of building a fresh one per identifier.
"""

from xmlparser import ArticleMeta, ParsedArticle

import ahbackend.api.api as api_module
from ahbackend.api.api import _MAX_IDENTIFIERS_PER_BATCH

_MANAGER_EMAIL = "manager@add-references-test.example"
_MANAGER_PASSWORD = "manager-secret"


def _manager_auth(db, make_user, make_project) -> tuple[dict, int]:
    project_id = make_project()
    auth = make_user(_MANAGER_EMAIL, _MANAGER_PASSWORD, can_manage=True)
    return auth, project_id


def test_a_batch_over_the_cap_is_rejected(client, db, make_user, make_project):
    auth, project_id = _manager_auth(db, make_user, make_project)
    identifiers = [str(i) for i in range(_MAX_IDENTIFIERS_PER_BATCH + 1)]

    r = client.post(
        f"/projects/{project_id}/references",
        json={"identifiers": identifiers},
        headers=auth,
    )

    assert r.status_code == 422, r.text


def test_a_batch_at_the_cap_is_accepted(
    client, db, make_user, make_project, monkeypatch
):
    """The cap is inclusive: exactly the limit still reaches the handler."""
    auth, project_id = _manager_auth(db, make_user, make_project)
    monkeypatch.setattr(
        api_module, "fetch_reference_from_ncbi", lambda pubmed_id, adapter: None
    )
    identifiers = [str(i) for i in range(_MAX_IDENTIFIERS_PER_BATCH)]

    r = client.post(
        f"/projects/{project_id}/references",
        json={"identifiers": identifiers},
        headers=auth,
    )

    assert r.status_code == 200, r.text
    assert r.json()["not_found"] == identifiers


def test_a_batch_of_new_ids_builds_exactly_one_adapter(
    client, db, make_user, make_project, monkeypatch
):
    """Regression for the fix: one ``NCBIAdapter`` per request, not one per id.

    Before the fix, ``fetch_reference_from_ncbi`` built its own adapter (and
    therefore its own ``httpx.Client``) on every call, so a batch of N
    never-seen-before pubmed ids instantiated N adapters. This counts
    constructions instead of timing wall-clock, since the sandbox this test
    runs in has no live NCBI access.
    """
    auth, project_id = _manager_auth(db, make_user, make_project)

    instances = []

    class _CountingAdapter(api_module.NCBIAdapter):
        def __init__(self) -> None:
            super().__init__()
            instances.append(self)

        def article_ids(self, pubmed_id: str) -> dict[str, str]:
            return {}

        def pubmed_record(self, pubmed_id: str):
            return object()

    monkeypatch.setattr(api_module, "NCBIAdapter", _CountingAdapter)
    monkeypatch.setattr(
        "ahbackend.fetch.parse_pubmed_article",
        lambda record: ParsedArticle(
            meta=ArticleMeta(
                title="T", authors="A", journal="J", volume="1", pages="1-2"
            ),
            abstract=None,
            body=None,
        ),
    )

    pubmed_ids = [str(30000000 + i) for i in range(5)]
    r = client.post(
        f"/projects/{project_id}/references",
        json={"identifiers": pubmed_ids},
        headers=auth,
    )

    assert r.status_code == 200, r.text
    assert r.json()["imported"] == len(pubmed_ids)
    assert len(instances) == 1
