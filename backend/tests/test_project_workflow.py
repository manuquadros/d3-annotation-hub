"""Which role annotates and which curates follows the project's workflow.

Three-tier (default): annotators annotate, curators curate, managers only
administer. Two-tier (``curators_annotate``): curators annotate, managers
curate, and there is no annotator role.
"""

import pytest

_PW = "secret-pw"


@pytest.fixture()
def project(make_project) -> int:
    return make_project()


def _member(db, make_user, project_id: int, email: str, *roles: str):
    auth = make_user(email, _PW)
    user = db.get_user(email)
    for role in roles:
        db.add_project_member(project_id, user.user_id, role)
    return auth


def _set_two_tier(db, project_id: int) -> None:
    db.set_project_curators_annotate(project_id, True)


def _caps(client, auth, project_id: int) -> tuple[bool, bool]:
    r = client.get(
        "/me/project-roles", params={"project_id": project_id}, headers=auth
    )
    assert r.status_code == 200, r.text
    return r.json()["can_annotate"], r.json()["can_curate"]


@pytest.mark.parametrize(
    ("two_tier", "role", "expected"),
    [
        (False, "annotator", (True, False)),
        (False, "curator", (False, True)),
        (False, "manager", (False, False)),
        (True, "curator", (True, False)),
        (True, "manager", (False, True)),
    ],
)
def test_capabilities_follow_the_workflow(
    client, db, make_user, project, two_tier, role, expected
):
    auth = _member(db, make_user, project, "u@wf.example", role)
    if two_tier:
        _set_two_tier(db, project)

    assert _caps(client, auth, project) == expected
    queue = client.get(f"/projects/{project}/curation/queue", headers=auth)
    assert queue.status_code == (200 if expected[1] else 403)


def test_manager_deletes_and_restores_the_annotator_role(
    client, db, make_user, project
):
    auth = _member(db, make_user, project, "m@wf.example", "manager")
    url = f"/projects/{project}/roles/annotator"

    assert client.delete(url, headers=auth).status_code == 204
    assert db.get_project(project).curators_annotate is True
    assert client.post(url, headers=auth).status_code == 204
    assert db.get_project(project).curators_annotate is False


def test_non_manager_cannot_delete_the_annotator_role(
    client, db, make_user, project
):
    auth = _member(db, make_user, project, "c@wf.example", "curator")

    r = client.delete(f"/projects/{project}/roles/annotator", headers=auth)

    assert r.status_code == 403
    assert db.get_project(project).curators_annotate is False


def test_annotator_role_kept_while_annotators_remain(
    client, db, make_user, project
):
    auth = _member(db, make_user, project, "m@wf.example", "manager")
    _member(db, make_user, project, "a@wf.example", "annotator")

    r = client.delete(f"/projects/{project}/roles/annotator", headers=auth)

    assert r.status_code == 409
    assert "a@wf.example" in r.json()["detail"]
    assert db.get_project(project).curators_annotate is False


def test_two_tier_project_refuses_the_annotator_role(
    client, db, make_user, project
):
    auth = _member(db, make_user, project, "m@wf.example", "manager")
    _set_two_tier(db, project)

    r = client.post(
        f"/projects/{project}/members",
        json={"email": "new@wf.example", "role": "annotator"},
        headers=auth,
    )

    assert r.status_code == 422
