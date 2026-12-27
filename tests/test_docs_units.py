"""The documentation benchmark: units of understanding, and a store of real pages."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "benchmarks"))
from docs_corpus import measure  # noqa: E402
from docs_units import tokens, units  # noqa: E402

LONG = "This sentence explains the idea at some length so that it counts as prose. " * 12


def holding(page: str, text: str, **kw) -> str:
    found = [u for u in units(page, **kw) if text in u]
    assert len(found) == 1, f"{text!r} is in {len(found)} units"
    return found[0]


def test_a_page_that_fits_is_one_unit():
    page = "# Buckets\n\nWhat a bucket is.\n\n![diagram](b.png)\n\n## Make one\n\n1. Open the console.\n\n```\nmake\n```\n\n## Check it\n\nLook for it."
    assert units(page) == [page]


def test_a_split_section_keeps_its_parents():
    page = f"# Lambda\n\nShort opening.\n\n## Triggers\n\n{LONG}\n\n### From S3\n\n{LONG}\n\n### From SQS\n\n{LONG}"
    unit = holding(page, "### From SQS", budget=300)
    assert unit.startswith("# Lambda\n\nShort opening.\n\n## Triggers")


def test_code_stays_with_the_prose_on_both_sides():
    page = f"# A\n\n{LONG}\n\nRun this command:\n\n```bash\ngo\n\n# not a heading\n```\n\nIn this example, go means go.\n\n{LONG}"
    unit = holding(page, "```bash", budget=280)
    assert "Run this command:" in unit and "# not a heading\n```" in unit and "go means go" in unit


def test_the_check_stays_with_its_procedure():
    body = "\n\n".join(f"## Task {n}\n\n{LONG}\n\n1. Do it." for n in range(4))
    page = f"# A\n\n{body}\n\n## Verify the result\n\nIt worked."
    assert "## Task 3" in holding(page, "It worked.", budget=600)


def test_a_complete_unit_is_not_padded():
    page = "# A\n\n" + "\n\n".join(f"## Topic {n}\n\n{LONG * 2}\n\n```\ncode {n}\n```" for n in range(9))
    assert all(u.count("## Topic") == 1 for u in units(page))


def test_a_long_table_is_cut_between_rows_and_keeps_its_header():
    rows = "\n".join(f"| name{n} | {'x' * 40} |" for n in range(200))
    page = f"# Limits\n\nThe limits are:\n\n| Name | Value |\n| --- | --- |\n{rows}"
    cut = units(page, budget=400)
    assert len(cut) > 3
    assert all("The limits are:" in u and "| Name | Value |" in u and tokens(u) <= 600 for u in cut)
    assert sum(u.count("| name") for u in cut) == 200


def test_a_language_tab_belongs_to_its_section():
    page = f"# A\n\n## Deploy\n\n{LONG}\n\n# [Bash](#tab/bash)\n\n{LONG}\n\n# [Python](#tab/python)\n\n{LONG}\n\n## After\n\nDone."
    assert "## Deploy" in holding(page, "#tab/python", budget=300)


@pytest.mark.parametrize("page", ["", "\n\n", "no heading", "```\nnever closed", "---\ntitle: x\n---\n", "# only", "| a |\n| - |"])
def test_odd_pages(page):
    assert "".join("".join(units(page)).split()) == "".join(page.split())


def test_nothing_is_lost_from_the_repos_own_docs():
    for path in (Path(__file__).parents[1] / "docs").rglob("*.md"):
        page = path.read_text("utf-8")
        kept = "\n".join(units(page, budget=300))
        assert not [x for x in page.splitlines() if x.strip(" #\t") and x.strip(" #\t") not in kept], path


def test_storing_the_same_docs_later_adds_only_what_changed(tmp_path):
    for when, last in (("old", "Three."), ("new", "Four.")):
        home = tmp_path / when / "guide"
        home.mkdir(parents=True)
        (home / "same.md").write_text("# Same\n\nOne.", "utf-8")
        (home / "changed.md").write_text(f"# Changed\n\n{last}", "utf-8")
    got = measure(tmp_path / "old", tmp_path / "new", tmp_path / "store")
    assert got["first"]["shards"] == 4  # two units and two page lists
    assert (got["later"]["pages_changed"], got["later"]["new_shards"]) == (1, 2)
    assert got["check"]["checked"] == 6
