from uuid import UUID

from d3textdb.schema import UserAuth

from ahbackend.api.api import can_access_project, can_curate_project
from ahbackend.db.queries import _clamp_limit, _clamp_offset, _queue_label
from ahbackend.utils import cse_citation

_DUMMY_UUID = UUID("00000000-0000-0000-0000-000000000000")


def make_user_auth(
    *, is_super_user: bool = False, can_manage: bool = False
) -> UserAuth:
    return UserAuth(
        user_id=_DUMMY_UUID,
        hashed_password="",
        is_super_user=is_super_user,
        can_manage=can_manage,
    )


class TestCanAccessProject:
    def test_returns_true_when_user_has_a_project_role(self):
        assert can_access_project(None, ["annotator"])

    def test_returns_true_when_user_has_can_manage_and_no_roles(self):
        assert can_access_project(make_user_auth(can_manage=True), [])

    def test_returns_true_when_super_user_has_no_roles(self):
        assert can_access_project(make_user_auth(is_super_user=True), [])

    def test_returns_false_when_no_roles_and_plain_user(self):
        assert not can_access_project(make_user_auth(), [])

    def test_returns_false_when_user_auth_is_none_and_no_roles(self):
        assert not can_access_project(None, [])


class TestCanCurateProject:
    def test_returns_true_when_user_has_curator_role(self):
        assert can_curate_project(None, ["curator"])

    def test_returns_true_when_user_has_manager_role(self):
        assert can_curate_project(None, ["manager"])

    def test_returns_false_when_user_has_annotator_role_only(self):
        assert not can_curate_project(make_user_auth(), ["annotator"])

    def test_returns_false_when_user_auth_is_none_and_no_roles(self):
        assert not can_curate_project(None, [])


class TestCseCitation:
    def test_single_author(self):
        assert cse_citation("Smith, J.", 2004) == "Smith 2004"

    def test_two_authors(self):
        assert (
            cse_citation("Smith, J.; Jones, A.", 2004) == "Smith & Jones 2004"
        )

    def test_three_or_more_authors(self):
        assert (
            cse_citation("Smith, J.; Jones, A.; Williams, B.", 2004)
            == "Smith et al. 2004"
        )
        assert (
            cse_citation(
                "Bhakta, S.; Besra, G.S.; Upton, A.M.; Parish, T.", 2004
            )
            == "Bhakta et al. 2004"
        )

    def test_placeholder_year_is_dropped(self):
        assert cse_citation("Smith, J.", 0) == "Smith"
        assert cse_citation("Smith, J.; Jones, A.", 0) == "Smith & Jones"

    def test_empty_authors(self):
        assert cse_citation("", 2004) == "2004"


class TestQueueLabel:
    def test_a_reference_with_authors_and_a_year_shows_its_citation_key(self):
        assert _queue_label("Smith, J.", 2004, "A title") == "Smith 2004"

    def test_a_year_alone_still_builds_a_key(self):
        assert _queue_label("", 2004, "A title") == "2004"

    def test_a_pdf_with_no_author_or_year_shows_its_title(self):
        """ "0" names nothing; an imported PDF at least has a title."""
        assert _queue_label("", 0, "A parsed article") == "A parsed article"

    def test_a_reference_with_nothing_to_show_says_so_to_the_caller(self):
        """The caller falls back to the identifier on an empty label."""
        assert _queue_label("", 0, "") == ""


class TestClampPagination:
    """Defense-in-depth clamp behind the API-layer Query bounds (TICKET-20)."""

    def test_clamp_limit_raises_zero_and_negative_to_one(self):
        # SQLite reads `LIMIT -1` as unbounded; a floor of 1 neutralizes it.
        assert _clamp_limit(-1) == 1
        assert _clamp_limit(0) == 1

    def test_clamp_limit_leaves_positive_untouched(self):
        assert _clamp_limit(50) == 50

    def test_clamp_offset_floors_negative_at_zero(self):
        assert _clamp_offset(-3) == 0

    def test_clamp_offset_leaves_non_negative_untouched(self):
        assert _clamp_offset(7) == 7
