"""Integration tests for queueing and opening a reference by any identifier.

A reference carries a PubMed id, a DOI, both, or — for an article that came in
as a PDF — neither. Every one of them has to survive the whole annotator round
trip: listed in the queue, opened, saved, and marked complete. These tests run
the same round trip over all three identity shapes. Shared ``db``/``client``/
``login`` fixtures live in ``conftest.py``.
"""

from datetime import UTC, datetime

import pytest
from d3textdb.schema import AnnotationSnapshot, AnnotationState, Reference
from d3textdb.schema import User as DbUser
from sqlmodel import Session, select

_EMAIL = "annotator@identifier-test.example"
_PASSWORD = "identifier-secret"
_PMID = 31009001
_DOI = "10.1234/pdf-sourced"
_FOREIGN_PMID = 41009001
_ENTITY = "TEST:enzyme"

_IDENTITIES = {
    "pubmed_only": {"pubmed_id": _PMID},
    "doi_only": {"doi": _DOI},
    "neither": {},
}


@pytest.fixture(params=sorted(_IDENTITIES))
def queued(request, db, client):
    """One project holding a single reference of the parametrised identity.

    Yields ``(client, project_id, reference_id, auth)``.
    """
    user_id = db.create_user(DbUser(email=_EMAIL), _PASSWORD)
    project_id = db.create_project("Test Project", required_annotators=1)
    db.add_project_member(project_id, user_id, "annotator")

    reference_id = db.store_reference(
        Reference(
            authors="Doe J",
            title="Test article",
            journal="Test Journal",
            volume="1",
            pages="1-10",
            year=2024,
            abstract="Short abstract.",
            **_IDENTITIES[request.param],
        )
    )
    db.add_reference_to_project(project_id, reference_id)

    r = client.post("/token", data={"username": _EMAIL, "password": _PASSWORD})
    assert r.status_code == 200, r.text
    auth = {"Authorization": f"Bearer {r.json()['access_token']}"}
    return client, project_id, reference_id, auth


def _queued_identifier(client, project_id: int, auth: dict) -> str:
    r = client.get(f"/projects/{project_id}/queue", headers=auth)
    assert r.status_code == 200, r.text
    items = r.json()
    assert len(items) == 1
    return items[0]["ref"]


def test_queue_hands_out_a_usable_identifier(queued):
    client, project_id, reference_id, auth = queued
    identifier = _queued_identifier(client, project_id, auth)

    r = client.get(
        f"/reference/?ref_identifier={identifier}&project_id={project_id}",
        headers=auth,
    )
    assert r.status_code == 200, r.text
    assert r.json()["reference"]["reference_id"] == reference_id


def test_annotation_survives_a_save_and_reopen(queued):
    client, project_id, reference_id, auth = queued
    identifier = _queued_identifier(client, project_id, auth)
    url = f"/reference/?ref_identifier={identifier}&project_id={project_id}"

    annotation = client.get(url, headers=auth).json()
    annotation["entities"] = [
        {
            "entity_id": _ENTITY,
            "preferred_name": "Xylanase",
            "kind": "Enzyme",
            "confirmed": True,
        }
    ]
    annotation["pointers"] = [
        {
            "reference_id": reference_id,
            "entity_id": _ENTITY,
            "offset": 6,
            "length": 8,
        }
    ]
    r = client.post("/save/", json=annotation, headers=auth)
    assert r.status_code == 200, r.text

    reopened = client.get(url, headers=auth).json()
    assert reopened["reference"]["reference_id"] == reference_id
    assert [p["entity_id"] for p in reopened["pointers"]] == [_ENTITY]


def test_completion_toggles_for_the_queued_identifier(queued):
    client, project_id, _, auth = queued
    identifier = _queued_identifier(client, project_id, auth)

    r = client.post(
        f"/projects/{project_id}/queue/complete?ref={identifier}", headers=auth
    )
    assert r.status_code == 204, r.text
    items = client.get(f"/projects/{project_id}/queue", headers=auth).json()
    assert items[0]["completed"] is True

    r = client.delete(
        f"/projects/{project_id}/queue/complete?ref={identifier}", headers=auth
    )
    assert r.status_code == 204, r.text
    items = client.get(f"/projects/{project_id}/queue", headers=auth).json()
    assert items[0]["completed"] is False


def test_a_numeric_looking_identifier_int_rejects_is_not_found(queued):
    """``str.isdigit()`` is true for characters ``int()`` refuses.

    ``"²"`` is one of them, so a guard written as ``isdigit()`` alone lets it
    through to ``int()`` and turns an unresolvable identifier into a 500. The
    identity shape of the queued reference is irrelevant here; the fixture is
    reused only for a logged-in member of a project.
    """
    client, project_id, _, auth = queued

    for identifier in ("²", "ref:²"):
        r = client.get(
            f"/reference/?ref_identifier={identifier}&project_id={project_id}",
            headers=auth,
        )
        assert r.status_code == 404, r.text

        r = client.post(
            f"/projects/{project_id}/queue/complete?ref={identifier}",
            headers=auth,
        )
        assert r.status_code == 204, r.text

        r = client.delete(
            f"/projects/{project_id}/queue/complete?ref={identifier}",
            headers=auth,
        )
        assert r.status_code == 204, r.text


@pytest.fixture()
def foreign(queued, db):
    """A second project the annotator belongs to, holding no reference.

    The reference from ``queued`` stays in the first project, so naming it
    against this one is exactly a member of one project reaching into
    another. Yields ``(client, other_project_id, identifier, auth)``.
    """
    client, project_id, _, auth = queued
    user = db.get_user(_EMAIL)
    other_id = db.create_project("Other Project", required_annotators=1)
    db.add_project_member(other_id, user.user_id, "annotator")
    return client, other_id, _queued_identifier(client, project_id, auth), auth


def test_reading_a_reference_of_another_project_is_not_found(foreign):
    client, other_id, identifier, auth = foreign

    r = client.get(
        f"/reference/?ref_identifier={identifier}&project_id={other_id}",
        headers=auth,
    )
    assert r.status_code == 404, r.text


def test_saving_against_a_reference_of_another_project_is_not_found(
    queued, foreign
):
    client, project_id, reference_id, auth = queued
    _, other_id, identifier, _ = foreign

    annotation = client.get(
        f"/reference/?ref_identifier={identifier}&project_id={project_id}",
        headers=auth,
    ).json()
    annotation["project_id"] = other_id
    annotation["entities"] = [
        {
            "entity_id": _ENTITY,
            "preferred_name": "Xylanase",
            "kind": "Enzyme",
            "confirmed": True,
        }
    ]
    annotation["pointers"] = [
        {
            "reference_id": reference_id,
            "entity_id": _ENTITY,
            "offset": 6,
            "length": 8,
        }
    ]

    r = client.post("/save/", json=annotation, headers=auth)
    assert r.status_code == 404, r.text


def test_completing_a_reference_of_another_project_writes_nothing(foreign, db):
    """Both verbs answer 204 for a ref they cannot resolve, so the proof that
    nothing happened has to be read off the snapshot table."""
    client, other_id, identifier, auth = foreign

    r = client.post(
        f"/projects/{other_id}/queue/complete?ref={identifier}", headers=auth
    )
    assert r.status_code == 204, r.text
    with Session(db.engine) as session:
        assert session.exec(select(AnnotationSnapshot)).all() == []


def test_uncompleting_a_reference_of_another_project_deletes_nothing(
    queued, foreign, db
):
    """Seeded with the very row an unguarded complete verb would have left.

    Deleting a snapshot is keyed on the (project, user, reference) triple, so
    the only rows a foreign identifier can reach are ones the gap itself
    created; the guard has to stop the delete resolving that reference at all.
    """
    _, _, reference_id, _ = queued
    client, other_id, identifier, auth = foreign
    user = db.get_user(_EMAIL)
    with Session(db.engine) as session:
        session.add(
            AnnotationSnapshot(
                project_id=other_id,
                user_id=user.user_id,
                reference_id=reference_id,
                content_hash="",
                created_at=datetime.now(UTC),
            )
        )
        session.commit()

    r = client.delete(
        f"/projects/{other_id}/queue/complete?ref={identifier}", headers=auth
    )
    assert r.status_code == 204, r.text
    with Session(db.engine) as session:
        assert len(session.exec(select(AnnotationSnapshot)).all()) == 1


def test_saving_with_a_crossed_identifier_probe_is_not_found(queued, db):
    """A probe naming its own reference_id but a foreign pubmed_id.

    ``resolve_stored_reference`` must resolve pubmed_id before reference_id,
    the same order ``store_reference`` uses to pick its upsert conflict
    target. A reference_id-first guard would pass this probe on the caller's
    own row while the store upserts onto the foreign one — vetting one row
    and writing another.
    """
    client, project_id, own_reference_id, auth = queued

    foreign_project_id = db.create_project(
        "Foreign Project", required_annotators=1
    )
    foreign_reference_id = db.store_reference(
        Reference(
            authors="Roe J",
            title="Foreign article",
            journal="Foreign Journal",
            volume="1",
            pages="1-10",
            year=2024,
            abstract="Foreign abstract.",
            pubmed_id=_FOREIGN_PMID,
        )
    )
    db.add_reference_to_project(foreign_project_id, foreign_reference_id)

    identifier = _queued_identifier(client, project_id, auth)
    annotation = client.get(
        f"/reference/?ref_identifier={identifier}&project_id={project_id}",
        headers=auth,
    ).json()
    annotation["reference"]["reference_id"] = own_reference_id
    annotation["reference"]["pubmed_id"] = _FOREIGN_PMID
    annotation["entities"] = [
        {
            "entity_id": _ENTITY,
            "preferred_name": "Xylanase",
            "kind": "Enzyme",
            "confirmed": True,
        }
    ]
    annotation["pointers"] = [
        {
            "reference_id": own_reference_id,
            "entity_id": _ENTITY,
            "offset": 6,
            "length": 8,
        }
    ]

    r = client.post("/save/", json=annotation, headers=auth)
    assert r.status_code == 404, r.text

    with Session(db.engine) as session:
        assert (
            session.exec(
                select(AnnotationState).where(
                    AnnotationState.reference_id == foreign_reference_id
                )
            ).all()
            == []
        )
