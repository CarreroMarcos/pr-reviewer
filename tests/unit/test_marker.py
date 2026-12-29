"""T007: canonical marker exact-string cases (ARCHITECTURE.md §2.8).

The marker is assembled by worker code only; the model never emits it. Exact form:
`<!-- pr-reviewer:canonical:v1:{repo_full_name}#{pr_number} -->`.
"""

import pytest

from common.marker import build_marker


@pytest.mark.parametrize(
    ("repo_full_name", "pr_number", "expected"),
    [
        (
            "CarreroMarcos/pr-reviewer",
            42,
            "<!-- pr-reviewer:canonical:v1:CarreroMarcos/pr-reviewer#42 -->",
        ),
        (
            "octo-org/hello-world",
            1,
            "<!-- pr-reviewer:canonical:v1:octo-org/hello-world#1 -->",
        ),
        (
            "a/b",
            7,
            "<!-- pr-reviewer:canonical:v1:a/b#7 -->",
        ),
        (
            "my-org/my.repo-name_123",
            1000000000,
            "<!-- pr-reviewer:canonical:v1:my-org/my.repo-name_123#1000000000 -->",
        ),
    ],
)
def test_exact_marker_string(repo_full_name, pr_number, expected):
    assert build_marker(repo_full_name, pr_number) == expected
    assert build_marker(repo_full_name, pr_number) == build_marker(repo_full_name, pr_number)


def test_distinct_inputs_yield_distinct_markers():
    markers = {
        build_marker("octo-org/hello-world", 1),
        build_marker("octo-org/hello-world", 2),
        build_marker("other-org/hello-world", 1),
    }
    assert len(markers) == 3
