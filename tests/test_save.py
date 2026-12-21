"""Tests for the CSV, Excel file, and the memory of listings already seen."""

import json
import os
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from listings import OUTPUT_FIELDS, identity_keys, listing_key
from save_results import (
    COLUMN_WIDTHS,
    SEEN_TTL_DAYS,
    SeenMemory,
    load_seen,
    save_seen,
    save_seen_memory,
    write_daily_files,
    write_outputs,
)


def _row(**overrides):
    base = {
        "is_new": "yes",
        "title": "Market Research Analyst",
        "company": "Ipsos",
        "location": "Milano, LOM, Italy",
        "date_posted": "2026-10-19",
        "source": "indeed",
        "source_type": "aggregator",
        "url": "https://it.indeed.com/viewjob?jk=sample",
        "description": "Study how people shop.",
        "role_searched": "Market Research Analyst",
        "place_searched": "Milan, Italy",
    }
    base.update(overrides)
    return base


def test_write_outputs_creates_csv_and_excel_with_friendly_headers(tmp_path):
    csv_path = tmp_path / "output" / "jobs.csv"
    excel_path = tmp_path / "output" / "jobs.xlsx"
    write_outputs([_row()], csv_path, excel_path)

    csv_text = csv_path.read_text(encoding="utf-8-sig")
    assert csv_text.splitlines()[0].startswith("New since last run,Title,Company")
    assert "Ipsos" in csv_text
    assert "Study how people shop." in csv_text

    workbook = load_workbook(excel_path)
    sheet = workbook["Jobs"]
    headers = [cell.value for cell in sheet[1]]
    assert headers == [
        "New since last run",
        "Title",
        "Company",
        "Location",
        "Date posted",
        "Source",
        "Source type",
        "URL",
        "Description",
        "Role searched",
        "Place searched",
        "Salary",
        "Job type",
        "Remote",
        "Level",
        "Languages",
        "Visa",
        "Visa fit",
        "Language fit",
    ]
    assert sheet.auto_filter.ref == "A1:S2"
    assert sheet["A2"].value == "yes"
    assert sheet["G2"].value == "aggregator"
    assert sheet["H2"].value == "https://it.indeed.com/viewjob?jk=sample"
    assert sheet["H2"].hyperlink.target == "https://it.indeed.com/viewjob?jk=sample"
    assert sheet.auto_filter.ref is not None
    assert sheet.freeze_panes == "A2"
    assert "how to read" in workbook["About this file"]["A1"].value.lower()
    about = " ".join(
        str(cell.value)
        for row in workbook["About this file"].iter_rows()
        for cell in row
        if cell.value
    )
    assert "Milan" not in about
    assert "location name from your config" in about
    assert "guessed from the text" in about
    assert "Data sources" in about
    assert "https://remoteok.com" in about
    for _key, label in OUTPUT_FIELDS:
        assert label in about
    assert "Mid-Senior" in about
    assert "job board" in about


def test_new_columns_show_salary_and_pass_through_safe_cell(tmp_path):
    csv_path = tmp_path / "jobs.csv"
    excel_path = tmp_path / "jobs.xlsx"
    write_outputs(
        [
            _row(
                salary="40,000–50,000 EUR/year",
                job_type="Full-time",
                is_remote="Yes",
                level="Entry",
                languages="=German",
                visa="No sponsorship (guessed from the text)",
            )
        ],
        csv_path,
        excel_path,
    )
    sheet = load_workbook(excel_path)["Jobs"]
    headers = [cell.value for cell in sheet[1]]
    values = {headers[index]: sheet.cell(2, index + 1).value for index in range(len(headers))}
    assert values["Salary"] == "40,000–50,000 EUR/year"
    assert values["Job type"] == "Full-time"
    assert values["Remote"] == "Yes"
    assert values["Level"] == "Entry"
    assert values["Languages"] == "'=German"
    assert values["Visa"] == "No sponsorship (guessed from the text)"
    assert sheet.freeze_panes == "A2"
    assert sheet.auto_filter.ref == "A1:S2"


def test_about_sheet_names_the_configured_places(tmp_path):
    excel_path = tmp_path / "jobs.xlsx"
    write_outputs([], tmp_path / "jobs.csv", excel_path, place_names=["Berlin, Germany", "Remote"])
    workbook = load_workbook(excel_path)
    about = " ".join(
        str(cell.value)
        for row in workbook["About this file"].iter_rows()
        for cell in row
        if cell.value
    )
    assert "Place searched is Berlin, Germany or Remote." in about


def test_write_daily_files_keeps_only_new_rows_and_counts_each_source(tmp_path):
    rows = [
        _row(is_new="yes", title="New role", source="indeed", source_type="aggregator"),
        _row(
            is_new="no",
            title="Already seen",
            source="Satispay careers, linkedin",
            source_type="company site",
            url="https://jobs.ashbyhq.com/satispay/1",
        ),
    ]
    when = datetime(2026, 10, 22, 16, 5, tzinfo=ZoneInfo("Europe/Rome"))
    summary = write_daily_files(
        rows,
        tmp_path / "output" / "new_jobs.csv",
        tmp_path / "output" / "last_run.json",
        when,
    )

    csv_lines = (tmp_path / "output" / "new_jobs.csv").read_text(encoding="utf-8-sig").splitlines()
    assert csv_lines[0].startswith("New since last run,Title,Company")
    assert len(csv_lines) == 2
    assert "New role" in csv_lines[1]
    assert "Already seen" not in "\n".join(csv_lines)

    saved = json.loads((tmp_path / "output" / "last_run.json").read_text(encoding="utf-8"))
    assert saved["run_at"] == "2026-10-22T16:05:00+02:00"
    assert saved["timezone"] == "Europe/Rome"
    assert saved["total_listings"] == 2
    assert saved["new_listings"] == 1
    assert saved["by_source"]["indeed"] == {"total": 1, "new": 1}
    assert saved["by_source"]["Satispay careers"] == {"total": 1, "new": 0}
    assert saved["by_source"]["linkedin"] == {"total": 1, "new": 0}
    assert saved["by_source_type"]["company site"] == {"total": 1, "new": 0}
    assert summary["new_listings"] == 1


def test_write_daily_files_writes_a_header_when_nothing_is_new(tmp_path):
    when = datetime(2026, 10, 23, 8, 0, tzinfo=ZoneInfo("Europe/Rome"))
    write_daily_files(
        [_row(is_new="no")],
        tmp_path / "output" / "new_jobs.csv",
        tmp_path / "output" / "last_run.json",
        when,
    )
    csv_lines = (tmp_path / "output" / "new_jobs.csv").read_text(encoding="utf-8-sig").splitlines()
    assert len(csv_lines) == 1
    assert csv_lines[0].startswith("New since last run,Title,Company")
    saved = json.loads((tmp_path / "output" / "last_run.json").read_text(encoding="utf-8"))
    assert saved["total_listings"] == 1
    assert saved["new_listings"] == 0


def test_seen_file_round_trip(tmp_path):
    path = tmp_path / "data" / "seen_jobs.json"
    row = _row()
    save_seen(path, {listing_key(row)})
    assert load_seen(path) == {listing_key(row)}
    assert load_seen(tmp_path / "missing.json") == set()
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["seen_keys"] == [listing_key(row)]
    assert listing_key(row) in saved["seen_on"]


def _header_widths(sheet):
    """Return (letter, header, width) for every non-empty header cell."""
    found = []
    for index, cell in enumerate(sheet[1], start=1):
        if cell.value in (None, ""):
            continue
        letter = get_column_letter(index)
        found.append((letter, cell.value, sheet.column_dimensions[letter].width))
    return found


def test_jobs_workbook_sets_an_explicit_width_for_every_header_column(tmp_path):
    excel_path = tmp_path / "jobs.xlsx"
    write_outputs([_row()], tmp_path / "jobs.csv", excel_path)
    workbook = load_workbook(excel_path)
    jobs = workbook["Jobs"]
    headers = [cell.value for cell in jobs[1]]
    assert headers[-2:] == ["Visa fit", "Language fit"]
    for letter, header, width in _header_widths(jobs):
        assert letter in COLUMN_WIDTHS, f"Jobs column {letter} ({header}) has no configured width"
        assert width == COLUMN_WIDTHS[letter], (
            f"Jobs column {letter} ({header}) width {width} != {COLUMN_WIDTHS[letter]}"
        )
        assert width != 13, f"Jobs column {letter} ({header}) is still the Excel default width"
    assert COLUMN_WIDTHS["R"] > 13
    assert COLUMN_WIDTHS["S"] > 13
    about = workbook["About this file"]
    assert about.column_dimensions["A"].width is not None
    assert about.column_dimensions["A"].width >= 80


def test_last_run_records_per_source_failures_and_keeps_existing_fields(tmp_path):
    when = datetime(2026, 10, 22, 16, 5, tzinfo=ZoneInfo("Europe/Rome"))
    summary = write_daily_files(
        [_row(is_new="yes")],
        tmp_path / "new_jobs.csv",
        tmp_path / "last_run.json",
        when,
        source_failures={
            "indeed": {"attempts": 2, "failed": 0},
            "linkedin": {"attempts": 2, "failed": 1},
        },
    )
    saved = json.loads((tmp_path / "last_run.json").read_text(encoding="utf-8"))
    assert saved["run_at"] == "2026-10-22T16:05:00+02:00"
    assert saved["timezone"] == "Europe/Rome"
    assert saved["total_listings"] == 1
    assert saved["new_listings"] == 1
    assert saved["by_source"]["indeed"] == {"total": 1, "new": 1}
    assert saved["by_source_type"]["aggregator"] == {"total": 1, "new": 1}
    assert saved["failures"] == {
        "total": 1,
        "by_source": {
            "indeed": {"attempts": 2, "failed": 0},
            "linkedin": {"attempts": 2, "failed": 1},
        },
    }
    assert summary["failures"]["total"] == 1


def test_old_seen_file_still_loads_and_expired_entries_are_dropped(tmp_path):
    path = tmp_path / "seen_jobs.json"
    path.write_text('{"seen_keys": ["url:https://example.com/a"]}\n', encoding="utf-8")
    assert load_seen(path) == {"url:https://example.com/a"}

    stale = time.time() - (SEEN_TTL_DAYS + 30) * 86400
    os.utime(path, (stale, stale))
    assert load_seen(path) == set()

    today = date(2026, 11, 26)
    fresh = (today - timedelta(days=3)).isoformat()
    old = (today - timedelta(days=SEEN_TTL_DAYS + 1)).isoformat()
    row = _row()
    memory = SeenMemory(
        {
            "url:https://example.com/old": {"seen_on": old, "sources": ["indeed"]},
            "url:https://example.com/recent": {"seen_on": fresh, "sources": ["indeed"]},
        }
    )
    memory.remember([row], today)
    save_seen_memory(path, memory)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert "url:https://example.com/old" not in saved["seen_keys"]
    assert "url:https://example.com/recent" in saved["seen_keys"]
    assert listing_key(row) in saved["seen_keys"]
    assert identity_keys(row) <= set(saved["seen_keys"])
    assert saved["seen_on"][listing_key(row)] == today.isoformat()
