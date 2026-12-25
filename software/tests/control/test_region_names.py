"""A region's name becomes a folder (Zarr) and the start of every file name (TIFF), on Windows too."""

import pytest

from control.utils import REGION_NAME_MAX_LENGTH, region_name_problem


@pytest.mark.parametrize(
    "name",
    [
        "R0",
        "tumor",
        "edge 2",
        "ctrl-1",
        "a_b",
        "10x left",
        "µ-slide",
        "对照",
        "हिंदी",  # a script whose letters carry marks
        "cafe\u0301",  # é as a letter and its mark, as a name pasted from a macOS file name has it
        "tumor margin left side slice 3 repeat 2",  # 39 characters: a name may be long
        "x" * REGION_NAME_MAX_LENGTH,
    ],
)
def test_a_name_of_letters_digits_spaces_hyphens_and_underscores_is_accepted(name):
    assert region_name_problem(name, ["R1", "other"]) is None


@pytest.mark.parametrize(
    "name",
    [
        "",
        "   ",
        " edge",
        "edge ",
        "edge.",
        ".",
        "..",
        "a/b",
        "a\\b",
        "1:10",
        "what?",
        "a*b",
        "<x>",
        'say "hi"',
        "a|b",
        "tab\there",
        "x" * (REGION_NAME_MAX_LENGTH + 1),
        "NUL",
        "con",
        "COM1",
        "LPT0",
        "COM\u00b9",  # with a superscript digit: reserved on Windows as well
        "lpt\u00b3",
        "lpt9.txt",
        # a folder could have these names, but only letters, digits, spaces, - and _ are allowed
        "10x (left)",
        "50% DMSO",
        "A+B",
        "#3",
        "v1.2",
        "day 3, well 4",
        "a[1]",
    ],
)
def test_any_other_name_is_refused(name):
    assert region_name_problem(name)


def test_a_name_another_region_has_is_refused_whatever_the_capitals():
    # edge and EDGE are two regions for Squid and one folder on Windows and macOS
    problem = region_name_problem("EDGE", ["R0", "edge"])

    assert problem and "edge" in problem
    assert region_name_problem("EDGE", ["R0", "R1"]) is None


def test_the_reason_says_which_characters():
    problem = region_name_problem("1:10?")

    assert ":" in problem and "?" in problem


@pytest.mark.parametrize(
    "name, other",
    [
        ("\u1100\u1161", "\uac00"),  # 가 as two code points and as one
        ("cafe\u0301", "caf\u00e9"),  # é as a letter and its mark, and as one code point
        ("CAFE\u0301", "caf\u00e9"),
    ],
)
def test_two_spellings_of_one_name_are_one_name(name, other):
    # macOS takes them as one folder: the second region's images would replace the first's
    assert region_name_problem(name, ["R0", other])
    assert region_name_problem(other, ["R0", name])
