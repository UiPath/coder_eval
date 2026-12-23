"""``replace_between`` and ``region``: the one marker-pair helper of every generated region."""

import pytest

from tools.generate.markers import region, replace_between


START, END = "<!-- x:start -->", "<!-- x:end -->"
PAGE = f"# Title\n\nhand-written\n\n{START}\nold body\n{END}\n\nfooter\n"


def test_the_body_between_the_markers_is_replaced_and_the_rest_is_kept() -> None:
    expected = f"# Title\n\nhand-written\n\n{START}\nnew body\n{END}\n\nfooter\n"
    assert replace_between(PAGE, START, END, "new body") == expected


def test_an_empty_region_is_filled() -> None:
    assert replace_between(f"{START}\n{END}\n", START, END, "body") == f"{START}\nbody\n{END}\n"


def test_replacing_twice_is_a_no_op() -> None:
    once = replace_between(PAGE, START, END, "body")
    assert replace_between(once, START, END, "body") == once


def test_a_missing_marker_raises() -> None:
    with pytest.raises(ValueError, match="not found"):
        replace_between("# Title\n", START, END, "body")


def test_region_returns_the_body() -> None:
    assert region(PAGE, START, END) == "old body"


def test_region_of_a_page_without_markers_raises() -> None:
    with pytest.raises(ValueError, match="not found"):
        region("# Title\n", START, END)


def test_a_doubled_pair_raises() -> None:
    with pytest.raises(ValueError, match="appears 2 times"):
        replace_between(PAGE + PAGE, START, END, "body")


def test_region_of_an_empty_region_is_empty() -> None:
    assert region(f"{START}\n{END}\n", START, END) == ""


def test_region_of_a_doubled_pair_raises() -> None:
    with pytest.raises(ValueError, match="appears 2 times"):
        region(PAGE + PAGE, START, END)
