import datetime as dt
import importlib.util
import sys
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "release", Path(__file__).parents[1] / "scripts" / "release.py"
)
assert _spec is not None and _spec.loader is not None
release = importlib.util.module_from_spec(_spec)
sys.modules["release"] = release
_spec.loader.exec_module(release)

HEADER = "# Changelog\n\nIntro.\n\n"
OLD = "## [0.1.3] - 2026-05-13\n\n### Added\n\n- Old thing.\n"
DATE = dt.date(2026, 9, 20)


def test_promote_dates_section_and_opens_empty_unreleased() -> None:
    text = HEADER + "## [Unreleased]\n\n### Fixed\n\n- New thing.\n\n" + OLD
    new, section = release.promote_unreleased(text, "0.2.0", DATE)
    assert new == (
        HEADER + "## [Unreleased]\n\n## [0.2.0] - 2026-09-20\n\n### Fixed\n\n"
        "- New thing.\n\n" + OLD
    )
    assert section == "### Fixed\n\n- New thing."


def test_promote_without_older_release() -> None:
    text = HEADER + "## [Unreleased]\n\n### Added\n\n- Only thing.\n"
    new, section = release.promote_unreleased(text, "0.1.0", DATE)
    assert new.endswith(
        "## [0.1.0] - 2026-09-20\n\n### Added\n\n- Only thing.\n"
    )
    assert section == "### Added\n\n- Only thing."


@pytest.mark.parametrize(
    "text",
    [
        HEADER + OLD,
        HEADER + "## [Unreleased]\n\n### Fixed\n\n" + OLD,
        HEADER + "## [Unreleased]\n",
    ],
)
def test_promote_refuses_missing_or_empty_section(text: str) -> None:
    with pytest.raises(release.ReleaseError):
        release.promote_unreleased(text, "0.2.0", DATE)
