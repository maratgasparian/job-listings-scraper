"""Save the spreadsheet and remember which links we have already seen."""

from __future__ import annotations

import csv
import json
import os
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlparse

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from listings import OUTPUT_FIELDS, identity_keys, source_names


# A job that has not been seen for this many days can be new again.
SEEN_TTL_DAYS = 90

# A quiet green so the "yes" cells are easy to spot in Excel.
NEW_FILL = PatternFill("solid", fgColor="CDE9D6")
HEADER_FILL = PatternFill("solid", fgColor="1F4E79")
HEADER_FONT = Font(bold=True, color="FFFFFF")
NEW_FONT = Font(bold=True, color="1B7A3A")
LINK_FONT = Font(color="0563C1", underline="single")
# Light red for a visa or language blocker, light green when sponsorship is mentioned.
FIT_BLOCK_FILL = PatternFill("solid", fgColor="FFF4CCCC")
FIT_GOOD_FILL = PatternFill("solid", fgColor="FFD9EAD3")

# Characters Excel would treat as the start of a formula, including CSV injection.
_FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")


def safe_cell(value):
    """Keep text as text when a spreadsheet would otherwise run it as a formula.

    Leading spaces are ignored for the check, so " =1+1" is quoted too.
    A single quote in front is how Excel stores "this is text".
    """
    if not isinstance(value, str):
        return value
    if value.lstrip(" ").startswith(_FORMULA_STARTS):
        return "'" + value
    return value


def _atomic_replace(path: Path, write_tmp) -> None:
    """Write a sibling temp file, then replace the real one.

    A crash mid-write leaves the previous file in place.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        write_tmp(tmp)
        os.replace(tmp, path)
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


def _write_text_atomic(path: Path, text: str) -> None:
    _atomic_replace(path, lambda tmp: tmp.write_text(text, encoding="utf-8"))


COLUMN_WIDTHS = {
    "A": 22,
    "B": 42,
    "C": 28,
    "D": 34,
    "E": 16,
    "F": 28,
    "G": 16,
    "H": 48,
    "I": 72,
    "J": 36,
    "K": 24,
    "L": 28,
    "M": 22,
    "N": 12,
    "O": 12,
    "P": 28,
    "Q": 46,
    "R": 28,
    "S": 32,
}


def _apply_column_widths(sheet, header_count: int) -> None:
    """Set an explicit width for every exported header column."""
    for index in range(1, header_count + 1):
        letter = get_column_letter(index)
        width = COLUMN_WIDTHS.get(letter)
        if width is None:
            raise RuntimeError(f"No Excel column width configured for column {letter}")
        sheet.column_dimensions[letter].width = width


class SeenMemory:
    """Keys saved by earlier runs, with the day they were last seen.

    ``seen_keys`` in the file is the list of keys. ``seen_on`` and
    ``seen_sources`` are optional, so an older file still loads. A key
    with no date uses the file's modification time. A key older than
    SEEN_TTL_DAYS is forgotten. A role key with no recorded sources still
    counts for every site, which is how older files behaved.
    """

    def __init__(self, entries: dict[str, dict] | None = None) -> None:
        self.entries = entries or {}

    def active_keys(self, today: date) -> set[str]:
        return {key for key in self.entries if self._fresh(key, today)}

    def _fresh(self, key: str, today: date) -> bool:
        entry = self.entries.get(key)
        if not entry:
            return False
        age = _seen_age_days(entry.get("seen_on"), today)
        if age is None:
            return True
        return age <= SEEN_TTL_DAYS

    def _sources(self, key: str) -> set[str]:
        entry = self.entries.get(key) or {}
        return {str(item) for item in entry.get("sources") or []}

    def prune(self, today: date) -> None:
        stale = [key for key in self.entries if not self._fresh(key, today)]
        for key in stale:
            del self.entries[key]

    def remember(self, rows: list[dict], today: date) -> None:
        """Refresh keys from this run and drop ones that have expired."""
        self.prune(today)
        for row in rows:
            sources = sorted(source_names(row))
            for key in identity_keys(row):
                entry = self.entries.get(key)
                if entry is None:
                    self.entries[key] = {"seen_on": today.isoformat(), "sources": sources}
                    continue
                entry["seen_on"] = today.isoformat()
                merged = set(entry.get("sources") or [])
                merged.update(sources)
                entry["sources"] = sorted(merged)

    def row_was_seen(self, row: dict, today: date | None = None) -> bool:
        """True when this posting was saved recently.

        The same link is not new. The same title and company from another
        site is not new. A different link on a site that already listed
        that title is still new.
        """
        current = today or date.today()
        keys = identity_keys(row)
        urls = [key for key in keys if str(key).startswith("url:")]
        if any(self._fresh(key, current) for key in urls):
            return True
        sources = source_names(row)
        for key in keys:
            if str(key).startswith("url:"):
                continue
            if not self._fresh(key, current):
                continue
            known = self._sources(key)
            # No link, an older file with no sources, or a source we have
            # not recorded yet: the title and company were already saved.
            if not urls or not known or not sources or not (sources <= known):
                return True
        return False


def _seen_age_days(seen_on: object, today: date) -> int | None:
    if not isinstance(seen_on, str) or not seen_on.strip():
        return None
    try:
        stamped = date.fromisoformat(seen_on.strip()[:10])
    except ValueError:
        return None
    return (today - stamped).days


def _memory_from_data(data: object, file_path: Path) -> SeenMemory:
    keys = _seen_keys(data)
    dated = data.get("seen_on") if isinstance(data, dict) else None
    sourced = data.get("seen_sources") if isinstance(data, dict) else None
    if not isinstance(dated, dict):
        dated = {}
    if not isinstance(sourced, dict):
        sourced = {}
    fallback = datetime.fromtimestamp(file_path.stat().st_mtime).date().isoformat()
    entries: dict[str, dict] = {}
    for key in keys:
        raw_date = dated.get(key)
        if isinstance(raw_date, str) and raw_date.strip():
            seen_on = raw_date.strip()[:10]
        else:
            seen_on = fallback
        raw_sources = sourced.get(key)
        sources: list[str] = []
        if isinstance(raw_sources, list):
            sources = sorted(
                {str(item).strip().casefold() for item in raw_sources if str(item).strip()}
            )
        entries[key] = {"seen_on": seen_on, "sources": sources}
    return SeenMemory(entries)


def _memory_payload(memory: SeenMemory) -> dict:
    keys = sorted(memory.entries)
    return {
        "seen_keys": keys,
        "seen_on": {key: str(memory.entries[key].get("seen_on") or "") for key in keys},
        "seen_sources": {
            key: list(memory.entries[key].get("sources") or [])
            for key in keys
            if memory.entries[key].get("sources")
        },
    }


def load_seen_memory(path: str | Path) -> SeenMemory:
    """The seen file, including dates. A missing file means nothing yet.

    A broken file is renamed aside and this run starts with an empty memory,
    so one bad file cannot stop the search or wipe the old bytes in place.
    """
    file_path = Path(path)
    if not file_path.exists():
        return SeenMemory()
    try:
        data = json.loads(file_path.read_text(encoding="utf-8"))
        return _memory_from_data(data, file_path)
    except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
        dest = _rename_corrupt(file_path)
        print(
            f"Could not read {file_path.name}. It was renamed to {dest.name}. "
            "This run will treat every listing as new.",
            flush=True,
        )
        return SeenMemory()


def load_seen(path: str | Path) -> set[str]:
    """Keys saved recently. A missing or expired file contributes nothing."""
    return load_seen_memory(path).active_keys(date.today())


def _seen_keys(data: object) -> set[str]:
    if not isinstance(data, dict):
        raise ValueError("The seen file should be a JSON object.")
    raw = data.get("seen_keys", [])
    if raw is None:
        raw = []
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        raise ValueError("seen_keys should be a list of text.")
    return set(raw)


def _rename_corrupt(file_path: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = file_path.with_name(f"seen_jobs.corrupt-{stamp}.json")
    counter = 2
    while dest.exists():
        dest = file_path.with_name(f"seen_jobs.corrupt-{stamp}-{counter}.json")
        counter += 1
    os.replace(file_path, dest)
    return dest


def save_seen_memory(path: str | Path, memory: SeenMemory) -> None:
    """Write the memory file. Sorted keys keep the file stable between runs."""
    _write_text_atomic(Path(path), json.dumps(_memory_payload(memory), indent=2) + "\n")


def save_seen(path: str | Path, keys: set[str]) -> None:
    """Write keys that were just seen. Older callers pass a set of strings."""
    today = date.today().isoformat()
    memory = SeenMemory({key: {"seen_on": today, "sources": []} for key in keys})
    save_seen_memory(path, memory)


def note_source_attempt(log: dict | None, name: str, *, failed: bool) -> None:
    """Count one search against a source. ``log`` is None in older callers."""
    if log is None:
        return
    label = str(name or "").strip() or "unknown"
    bucket = log.setdefault(label, {"attempts": 0, "failed": 0})
    bucket["attempts"] += 1
    if failed:
        bucket["failed"] += 1


def _bump(counts: dict[str, dict[str, int]], name: str, is_new: bool) -> None:
    bucket = counts.setdefault(name, {"total": 0, "new": 0})
    bucket["total"] += 1
    if is_new:
        bucket["new"] += 1


def run_summary(rows: list[dict], run_at, source_failures: dict | None = None) -> dict:
    """Totals for one run. A job found on two sites is counted under each name.

    total_listings is the number of rows, so it can be smaller than the sum
    of by_source when one row names more than one site. ``failures`` is
    added only when the caller counted searches, so older summaries stay
    the same shape.
    """
    by_source: dict[str, dict[str, int]] = {}
    by_source_type: dict[str, dict[str, int]] = {}
    for row in rows:
        is_new = row.get("is_new") == "yes"
        source_type = (row.get("source_type") or "aggregator").strip() or "aggregator"
        _bump(by_source_type, source_type, is_new)
        names = [part.strip() for part in (row.get("source") or "").split(",") if part.strip()]
        for name in names or ["unknown"]:
            _bump(by_source, name, is_new)
    summary = {
        "run_at": run_at.isoformat(timespec="seconds"),
        "timezone": _timezone_label(run_at),
        "total_listings": len(rows),
        "new_listings": sum(1 for row in rows if row.get("is_new") == "yes"),
        "by_source": dict(sorted(by_source.items())),
        "by_source_type": dict(sorted(by_source_type.items())),
    }
    if source_failures is not None:
        cleaned = {}
        for name in sorted(source_failures):
            item = source_failures[name] or {}
            cleaned[name] = {
                "attempts": int(item.get("attempts", 0)),
                "failed": int(item.get("failed", 0)),
            }
        summary["failures"] = {
            "total": sum(item["failed"] for item in cleaned.values()),
            "by_source": cleaned,
        }
    return summary


def write_daily_files(
    rows: list[dict],
    new_csv_path: str | Path,
    last_run_path: str | Path,
    run_at,
    source_failures: dict | None = None,
) -> dict:
    """Write the new-only spreadsheet and the small JSON summary of this run.

    When nothing is new, the CSV still gets the header row.
    """
    summary = run_summary(rows, run_at, source_failures)
    new_rows = [row for row in rows if row.get("is_new") == "yes"]
    _write_csv(new_rows, Path(new_csv_path))
    _write_text_atomic(Path(last_run_path), json.dumps(summary, indent=2) + "\n")
    return summary


def _timezone_label(run_at) -> str:
    """The name of the clock used for this run."""
    tz = getattr(run_at, "tzinfo", None)
    if tz is None:
        return ""
    key = getattr(tz, "key", None)
    if isinstance(key, str) and key:
        return key
    try:
        name = run_at.tzname()
    except Exception:
        name = None
    return name or ""


def write_outputs(
    rows: list[dict],
    csv_path: str | Path,
    excel_path: str | Path,
    place_names: list[str] | None = None,
) -> Path:
    """Write both spreadsheets. CSV opens anywhere. Excel has filters and links.

    Returns the Excel path that was actually written. That can differ when
    jobs.xlsx is open in Excel and the file is saved under a new name.
    """
    csv_file = Path(csv_path)
    excel_file = Path(excel_path)
    _write_csv(rows, csv_file)
    return _write_excel(rows, excel_file, place_names)


def announce_links(count: int) -> None:
    """Tell the user where the ready search links were written."""
    if count:
        print(f"Also see output/links.md for {count} ready search links.", flush=True)


def _write_csv(rows: list[dict], path: Path) -> None:
    # utf-8-sig adds a marker so Excel on Windows shows accents (è, à) correctly.
    headers = [safe_cell(label) for _, label in OUTPUT_FIELDS]

    def write(tmp: Path) -> None:
        with tmp.open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.writer(handle)
            writer.writerow(headers)
            for row in rows:
                writer.writerow([safe_cell(row.get(key, "")) for key, _ in OUTPUT_FIELDS])

    _atomic_replace(path, write)


def _place_sentence(place_names: list[str] | None) -> str:
    """Say which configured places can appear in the Place searched column."""
    prefix = "Role searched is the phrase from config.yaml that found the posting. "
    if not place_names:
        return prefix + "Place searched is a location name from your config, or Remote."
    if len(place_names) == 1:
        shown = place_names[0]
    else:
        shown = ", ".join(place_names[:-1]) + " or " + place_names[-1]
    return prefix + f"Place searched is {shown}."


def _fit_fill(key: str, value: object):
    """A light fill for a fit cell, or None when the cell stays plain."""
    text = "" if value is None else str(value)
    if key == "visa_fit" and text == "Sponsorship mentioned":
        return FIT_GOOD_FILL
    if text == "Says no sponsorship" or text.startswith("Needs ") or text.startswith("Posting in "):
        return FIT_BLOCK_FILL
    return None


def _http_link(url: object) -> str | None:
    """An http(s) address, or None. Other schemes are left as plain text."""
    if not isinstance(url, str):
        return None
    text = url.strip()
    if not text:
        return None
    if urlparse(text).scheme.lower() not in {"http", "https"}:
        return None
    return text


def _write_excel(rows: list[dict], path: Path, place_names: list[str] | None = None) -> Path:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Jobs"
    headers = [safe_cell(label) for _, label in OUTPUT_FIELDS]
    sheet.append(headers)
    for cell in sheet[1]:
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(vertical="center")

    url_column = next(index for index, (key, _) in enumerate(OUTPUT_FIELDS, start=1) if key == "url")
    description_column = next(
        index for index, (key, _) in enumerate(OUTPUT_FIELDS, start=1) if key == "description"
    )
    fit_columns = [
        (key, index)
        for index, (key, _) in enumerate(OUTPUT_FIELDS, start=1)
        if key in {"visa_fit", "language_fit"}
    ]
    for row in rows:
        values = [safe_cell(row.get(key, "")) for key, _ in OUTPUT_FIELDS]
        sheet.append(values)
        row_number = sheet.max_row
        if row.get("is_new") == "yes":
            first = sheet.cell(row_number, 1)
            first.fill = NEW_FILL
            first.font = NEW_FONT
        link_url = _http_link(row.get("url") or "")
        if link_url:
            link = sheet.cell(row_number, url_column)
            link.hyperlink = link_url
            link.font = LINK_FONT
        sheet.cell(row_number, description_column).alignment = Alignment(
            wrap_text=True, vertical="top"
        )
        for key, column in fit_columns:
            fill = _fit_fill(key, row.get(key, ""))
            if fill is not None:
                sheet.cell(row_number, column).fill = fill
        sheet.row_dimensions[row_number].height = 32

    last_row = max(sheet.max_row, 1)
    last_column = get_column_letter(len(headers))
    sheet.auto_filter.ref = f"A1:{last_column}{last_row}"
    sheet.freeze_panes = "A2"
    sheet.row_dimensions[1].height = 22
    _apply_column_widths(sheet, len(headers))
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.fitToPage = True
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0
    sheet.sheet_properties.pageSetUpPr.fitToPage = True

    about = workbook.create_sheet("About this file")
    about["A1"] = "How to read this file"
    about["A1"].font = Font(bold=True, size=16, color="1F4E79")
    lines = [
        "Each row on the Jobs sheet is one job posting collected by scrape.py.",
        "Open output/shortlist.xlsx and the Top-N sheet for the short list to read first. This Jobs sheet is the full search.",
        "New since last run is yes when that posting was not saved in data/seen_jobs.json in the last 90 days.",
        "On a first run, every row says yes. Later runs say yes only for postings that were not saved in that window. A different link on the same site can still be new.",
        "Use the dropdown arrows in the header row to filter. Choose yes to see only the new listings.",
        _place_sentence(place_names),
        "Description is a short snippet, not the full advert. Open the URL for the full posting.",
        "Salary is the pay range when the source gave one, such as 40,000–50,000 EUR/year. A blank cell means the source did not say.",
        "A minimum salary in the config compares a known yearly amount only. Monthly pay is multiplied by 12 and hourly pay by 2,080. Rows with no salary are kept.",
        "Job type is Full-time, Part-time, Contract, Internship, or Temporary when the source says. Remote is Yes, No, or Unknown.",
        "Level is Entry, Mid-Senior, Senior, or Unknown. It uses the source's level when there is one, otherwise words in the title.",
        "Languages lists languages the description appears to require. Visa is No sponsorship, Sponsorship offered, or Unknown. Both are guessed from the text, not confirmed by the employer.",
        "Visa fit and Language fit use your answers. Sponsorship mentioned is shaded green. A job that says it will not sponsor, that needs a language you did not list, or whose posting is in another language, is shaded red and sorted last. Those rows are removed only when you choose to hide jobs that do not fit.",
        "Source type is company site, job board, remote board, or aggregator. Sort or filter that column to see the less crowded sources first. Company site means the company's own careers page. Job board means a country or startup board.",
        "Jobs sheet columns, in order: "
        + ", ".join(label for _, label in OUTPUT_FIELDS)
        + ".",
        "Ready search links for sites this program does not read are written to output/links.md.",
        "The same title at the same company on two sites is kept once. Two different links on the same site stay as two rows. The company site link is kept when a board lists the same role.",
        "Data sources: the company career pages and job boards you turned on, including Indeed and LinkedIn when they are enabled. Listings from Remote OK are included under their terms. Credit Remote OK: https://remoteok.com",
        "Entries in data/seen_jobs.json older than 90 days are dropped. Delete that file if you want the next run to treat every listing as new again.",
    ]
    for offset, line in enumerate(lines, start=3):
        about.cell(offset, 1, safe_cell(line))
    about.column_dimensions["A"].width = 120
    try:
        _atomic_replace(path, lambda tmp: workbook.save(tmp))
    except PermissionError:
        # Windows refuses to replace a workbook that Excel still has open.
        stamp = datetime.now().strftime("%Y%m%d-%H%M")
        alternate = path.with_name(f"{path.stem}-{stamp}{path.suffix}")
        _atomic_replace(alternate, lambda tmp: workbook.save(tmp))
        print(
            f"{path.name} is open in Excel; saved as {alternate} instead",
            flush=True,
        )
        return alternate
    return path
