"""Tests for the manager's per-document annotation progress overview."""

import pytest
from d3textdb.schema import Reference
from d3textdb.schema import User as DbUser

_PASSWORD = "hunter2-test"
_MANAGER = "manager@test.example"
_ALICE = "alice@test.example"
_BOB = "bob@test.example"


def _ref(pmid: int) -> Reference:
    return Reference(
        pubmed_id=pmid,
        authors="Doe J",
        title=f"Article {pmid}",
        journal="J",
        volume="1",
        pages="1",
        year=2024,
        abstract="A.",
    )


@pytest.fixture()
def ctx(db, client):
    """Two-annotator project with three references and one manager."""
    project_id = db.create_project("P", required_annotators=2)
    for email, role in (
        (_MANAGER, "manager"),
        (_ALICE, "annotator"),
        (_BOB, "annotator"),
    ):
        uid = db.create_user(DbUser(email=email), _PASSWORD)
        db.add_project_member(project_id, uid, role)
    ref_ids = {}
    for pmid in (1, 2, 3):
        ref_ids[str(pmid)] = db.store_reference(_ref(pmid))
        db.add_reference_to_project(project_id, ref_ids[str(pmid)])
    return client, project_id, ref_ids


def _complete(client, auth, project_id: int, pmid: int) -> None:
    r = client.post(
        f"/projects/{project_id}/queue/complete?ref={pmid}", headers=auth
    )
    assert r.status_code == 204, r.text


def _save(client, auth, project_id: int, pmid: int) -> None:
    r = client.get(
        f"/reference/?ref_identifier={pmid}&project_id={project_id}",
        headers=auth,
    )
    assert r.status_code == 200, r.text
    annotation = r.json()
    payload = {
        **annotation,
        "reference": {
            k: v
            for k, v in annotation["reference"].items()
            if k != "reference_id"
        },
    }
    r = client.post("/save/", json=payload, headers=auth)
    assert r.status_code == 200, r.text


def _progress(client, auth, project_id: int) -> dict:
    r = client.get(f"/projects/{project_id}/annotation-progress", headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


def test_status_follows_required_annotator_threshold(ctx, login):
    client, project_id, _ = ctx
    alice = login(_ALICE, _PASSWORD)
    bob = login(_BOB, _PASSWORD)
    _complete(client, alice, project_id, 1)
    _complete(client, bob, project_id, 1)
    _complete(client, alice, project_id, 2)

    body = _progress(client, login(_MANAGER, _PASSWORD), project_id)

    assert body["required_annotators"] == 2
    docs = {d["ref"]: d for d in body["documents"]}
    assert (docs["1"]["pubmed_id"], docs["1"]["doi"]) == (1, None)
    assert docs["1"]["status"] == "ready_for_curation"
    assert docs["1"]["completed_by"] == [_ALICE, _BOB]
    assert docs["2"]["status"] == "in_progress"
    assert docs["2"]["completed_by"] == [_ALICE]
    assert docs["3"]["status"] == "not_started"
    assert docs["3"]["completed_by"] == []


def test_saved_work_counts_as_in_progress_not_completed(ctx, login):
    client, project_id, _ = ctx
    alice = login(_ALICE, _PASSWORD)
    _save(client, alice, project_id, 3)

    body = _progress(client, login(_MANAGER, _PASSWORD), project_id)

    doc = next(d for d in body["documents"] if d["ref"] == "3")
    assert doc["status"] == "in_progress"
    assert doc["in_progress_by"] == [_ALICE]
    assert doc["completed_by"] == []


def test_completing_moves_annotator_out_of_in_progress(ctx, login):
    client, project_id, _ = ctx
    alice = login(_ALICE, _PASSWORD)
    _save(client, alice, project_id, 3)
    _complete(client, alice, project_id, 3)

    body = _progress(client, login(_MANAGER, _PASSWORD), project_id)

    doc = next(d for d in body["documents"] if d["ref"] == "3")
    assert doc["completed_by"] == [_ALICE]
    assert doc["in_progress_by"] == []


def test_annotator_is_refused(ctx, login):
    client, project_id, _ = ctx
    r = client.get(
        f"/projects/{project_id}/annotation-progress",
        headers=login(_ALICE, _PASSWORD),
    )
    assert r.status_code == 403


def test_each_document_carries_its_reference_id(ctx, login):
    client, project_id, ref_ids = ctx

    body = _progress(client, login(_MANAGER, _PASSWORD), project_id)

    assert {d["ref"]: d["reference_id"] for d in body["documents"]} == ref_ids
