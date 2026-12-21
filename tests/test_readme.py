"""README output columns and screenshot captions match the workbook."""

from pathlib import Path

from listings import OUTPUT_FIELDS


README = Path(__file__).resolve().parents[1] / "README.md"


def test_readme_output_table_lists_every_jobs_column():
    text = README.read_text(encoding="utf-8")
    start = text.index("## Output columns")
    end = text.index("## Project structure")
    table = text[start:end]
    for _key, label in OUTPUT_FIELDS:
        assert f"| {label} |" in table, f"README output table is missing {label}"
    assert "Visa fit" in table
    assert "Language fit" in table
    assert "job board" in table
    assert "Mid-Senior" in table
    assert "shortlist.xlsx" in table


def test_readme_screenshots_are_not_labelled_placeholders():
    text = README.read_text(encoding="utf-8")
    screenshots = text[text.index("## Screenshots") : text.index("## How it works")]
    assert "placeholder" not in screenshots.casefold()
    assert "docs/img/spreadsheet.png" in screenshots
    assert "docs/img/wizard.gif" in screenshots
    assert "run `python scrape.py --setup`" not in screenshots
    assert ".venv/bin/python scrape.py --setup" in screenshots


def test_readme_beginner_commands_use_the_venv_python():
    text = README.read_text(encoding="utf-8")
    for line in text.splitlines():
        stripped = line.strip().strip("`")
        if stripped.startswith("python scrape.py") or stripped.startswith("python setup"):
            raise AssertionError(f"bare python command in README: {line}")
        if "run `python scrape.py" in line or "run `python setup" in line:
            raise AssertionError(f"bare python command in README: {line}")
    assert ".venv/bin/python scrape.py" in text
    assert r".venv\Scripts\python.exe scrape.py" in text


def test_readme_beginner_path_stays_on_search_and_shortlist():
    text = README.read_text(encoding="utf-8")
    beginner = text[text.index("## For beginners") : text.index("## For developers")]
    folded = beginner.casefold()
    assert "### make a cv" not in folded
    assert "--cv" not in beginner
    assert "cover-letter" not in folded
    assert "cover letter" not in folded
    assert "cv generator" not in folded
    assert "shortlist.xlsx" in beginner
    assert "daily.py" not in text
