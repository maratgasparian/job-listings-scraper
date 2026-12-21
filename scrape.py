"""Collect job postings and save them to a spreadsheet.

Run it from the project folder, after the libraries are installed:

    .venv/bin/python scrape.py

On Windows:

    .venv\\Scripts\\python.exe scrape.py

The first run asks a few questions and writes config.yaml.
To change the search later:

    .venv/bin/python scrape.py --setup

To tailor a CV from one saved row:

    .venv/bin/python scrape.py --cv 1 --format us_resume

To answer questions and write a profile when you do not have a CV yet:

    .venv/bin/python scrape.py --cv-interview
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path

if __name__ == "__main__" and sys.version_info < (3, 10):
    from environment import python_version_problem

    print(python_version_problem(sys.version_info))
    raise SystemExit(1)

from zoneinfo import ZoneInfo

try:
    import yaml

    import setup_wizard
    from boards import collect_board_listings
    from config import Settings, load_config
    from environment import python_version_problem, report_skip
    from enrichment import bind_candidate, filters_active, passes_filters
    from listings import (
        apply_new_flags,
        dedupe,
        fit_group,
        sort_rows,
        title_is_excluded,
        title_is_relevant,
    )
    from regions import (
        _EXTRA_REGIONS,
        _generic_remote,
        build_location_rules,
        contains_phrase,
        country_from_location,
        excluded_region,
        is_home_region,
        matches_remote_region,
    )
    from link_outs import links_for_settings
    from save_results import (
        announce_links,
        load_seen_memory,
        note_source_attempt,
        save_seen_memory,
        write_daily_files,
        write_outputs,
    )
    from sources import fetch_listings, quiet_library_logs
except ModuleNotFoundError as exc:
    if __name__ == "__main__":
        from environment import missing_package_message

        print(missing_package_message(exc))
        raise SystemExit(1) from exc
    raise


def _clock_now(timezone_name: str):
    """Now in the configured timezone. An unknown label falls back to the computer clock."""
    if timezone_name:
        try:
            return datetime.now(ZoneInfo(timezone_name))
        except Exception:
            pass
    return datetime.now().astimezone()


def configure_logging(verbose: bool = False) -> None:
    """Show library errors only when --verbose was passed."""
    quiet_library_logs(verbose)


def _search_pairs(settings: Settings) -> list[tuple]:
    """Role, place, and site combinations that will actually be requested.

    A place can skip Indeed when that country is not one Indeed covers,
    or when the remote area is a different country.
    """
    pairs = []
    for role in settings.roles:
        for place in settings.places:
            for site in settings.sites:
                if site == "indeed" and not place.search_indeed:
                    continue
                pairs.append((role, place, site))
    return pairs


_STATE_SUFFIX = re.compile(r",\s*([A-Za-z]{2})\s*$")


@lru_cache(maxsize=1)
def _us_state_codes() -> frozenset[str]:
    path = Path(__file__).resolve().parent / "geodata" / "us_states.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return frozenset(str(code).upper() for code in raw)


@lru_cache(maxsize=1)
def _country_iso() -> dict[str, str]:
    path = Path(__file__).resolve().parent / "geodata" / "countries.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    found = {}
    for key, entry in raw.items():
        if isinstance(entry, dict) and entry.get("iso2"):
            found[str(key)] = str(entry["iso2"]).upper()
    return found


def _place_country(place) -> str:
    for text in (place.name, place.indeed_location, place.linkedin_location):
        found = country_from_location(str(text or ""))
        if found:
            return found
    return ""


def _other_country(location: str, country: str) -> bool:
    """True when an aggregator row names a different country than the place.

    A trailing ", XX" is a US state code, except when XX is this country's
    own ISO code. DE is Germany and also Delaware.
    """
    match = _STATE_SUFFIX.search(location.strip())
    if match and country != "usa":
        code = match.group(1).upper()
        city_country = country_from_location(location)
        if (
            code in _us_state_codes()
            and code != _country_iso().get(country, "")
            and city_country != country
        ):
            return True
    found = country_from_location(location)
    return bool(found) and found != country


def _remote_country(place, settings) -> str:
    """The country a remote search is for. The place wins, then the config."""
    named = str(getattr(place, "country", None) or "").strip()
    if named:
        return named.casefold()
    found = _place_country(place)
    if found:
        return found
    return str(getattr(settings, "country", None) or "").casefold()


def _rules_for_remote(settings, place):
    """Location rules for a remote aggregator search. None when no country is known."""
    rules = getattr(settings, "location_rules", None)
    if rules is not None:
        return rules
    country = _remote_country(place, settings)
    if not country:
        return None
    places = getattr(settings, "places", None) or [place]
    return build_location_rules(places, country, None)


def _names_other_region(location: str, rules) -> bool:
    """True when the text names a region this user did not ask for.

    "Europe" matches an EU search. "Worldwide" and a bare "Remote" do not
    name somewhere else. "Asia" does, unless that region was configured.
    """
    if matches_remote_region(location, rules) or _generic_remote(location, True):
        return False
    for label in _EXTRA_REGIONS:
        if contains_phrase(label, location) and not is_home_region(label, rules):
            return True
    return False


def _row_is_remote(row: dict | None) -> bool:
    if not row:
        return False
    value = str(row.get("is_remote") or "").strip().casefold()
    return value in {"yes", "true", "1", "remote"}


def _outside_aggregator(location: str, place, settings, rules, row: dict | None = None) -> bool:
    """True when an Indeed or LinkedIn row is tied to somewhere else.

    An office search drops another country. A remote search does too, and
    it also drops a region the user did not include. A bare "Remote", the
    searched country, and an open region such as Europe or Worldwide stay.
    """
    text = str(location or "")
    if not getattr(place, "remote", False):
        if _other_country(text, _place_country(place)):
            return True
        return _other_city(text, place, settings, is_remote=_row_is_remote(row))
    country = _remote_country(place, settings)
    if rules is not None and excluded_region(text, rules):
        return True
    if _other_country(text, country):
        return True
    if rules is not None and _names_other_region(text, rules):
        return True
    return False


def _other_city(location: str, place, settings, is_remote: bool = False) -> bool:
    """True when a city search got a posting that names a different city."""
    from boards import city_place_ok

    rules = getattr(settings, "location_rules", None)
    if rules is None:
        country = _place_country(place) or str(getattr(settings, "country", None) or "")
        places = getattr(settings, "places", None) or [place]
        if not country:
            return False
        rules = build_location_rules(places, country, None)
    return not city_place_ok(location, is_remote, rules)


def collect_listings(
    settings: Settings,
    fetch,
    pause=time.sleep,
    failure_log: dict | None = None,
) -> tuple[list[dict], int]:
    """Search every role, place, and site.

    `fetch(role, place, site)` returns rows, or raises if that one search
    fails. One failure does not throw away the listings already collected.
    The pause between searches is there so we do not hammer the sites.
    """
    searches = _search_pairs(settings)
    rows: list[dict] = []
    failures = 0
    for index, (role, place, site) in enumerate(searches):
        print(f'Searching {site} for "{role}" in {place.name}...', flush=True)
        try:
            found = fetch(role, place, site)
        except Exception as exc:
            failures += 1
            note_source_attempt(failure_log, site, failed=True)
            report_skip(exc)
            found = []
        else:
            note_source_attempt(failure_log, site, failed=False)
            phrases = (settings.title_keywords or {}).get(role, [])
            excludes = settings.exclude_keywords or []
            # Job sites return loosely related titles. When the config lists
            # phrases for this role, keep only titles that match one of them.
            # Rejected words are whole words, so "intern" does not drop "internal".
            before = len(found)
            filtered = False
            if settings.require_title_match and phrases:
                found = [row for row in found if title_is_relevant(row.get("title", ""), phrases)]
                filtered = True
            if excludes:
                found = [
                    row for row in found if not title_is_excluded(row.get("title", ""), excludes)
                ]
                filtered = True
            limited = filters_active(settings.filters)
            if limited:
                found = [row for row in found if passes_filters(row, settings.filters)]
                filtered = True
            dropped_country = 0
            dropped_city = 0
            # Indeed and LinkedIn are not checked by the company-page rules.
            # A row that names another country, or ends in a US state code
            # while this place is not in the US, does not belong in the file.
            # A city search also drops a posting that names a different city.
            # A remote search uses the same country check, and also drops a
            # region the user did not ask for. "Remote" and "Worldwide" stay.
            rules = _rules_for_remote(settings, place) if place.remote else None
            kept = []
            for row in found:
                location = str(row.get("location") or "")
                if _outside_aggregator(location, place, settings, rules, row):
                    if (
                        not place.remote
                        and _other_city(
                            location, place, settings, is_remote=_row_is_remote(row)
                        )
                        and not _other_country(location, _place_country(place))
                    ):
                        dropped_city += 1
                    else:
                        dropped_country += 1
                else:
                    kept.append(row)
            found = kept
            if filtered or dropped_country or dropped_city:
                if filtered:
                    reason = "after filters" if limited else "with a matching title"
                    message = f"  Found {before}, kept {len(found)} {reason}"
                else:
                    message = f"  Found {before}, kept {len(found)}"
                if dropped_country:
                    message += f", {dropped_country} dropped as another country"
                if dropped_city:
                    message += f", {dropped_city} dropped as another city"
                print(message + ".", flush=True)
            else:
                print(f"  Found {len(found)}.", flush=True)
        rows.extend(found)
        # Wait between searches, but not after the last one.
        if settings.pause_seconds and index != len(searches) - 1:
            pause(settings.pause_seconds)
    return dedupe(rows), failures


def hide_poor_fits(rows: list[dict], candidate) -> list[dict]:
    """Drop known blockers when the user asked to hide jobs that do not fit."""
    if candidate is None or not getattr(candidate, "strict", False):
        return rows
    kept = [row for row in rows if fit_group(row) < 2]
    hidden = len(rows) - len(kept)
    print(
        f"Hid {hidden} jobs that do not fit your visa or language answers.",
        flush=True,
    )
    return kept


def _run_search(
    config_path: Path,
    fetch=None,
    getter=None,
    verbose: bool = False,
    shortlist_enabled: bool = True,
    skip_fetch: bool = False,
) -> int:
    """Load a saved config, search, and write the spreadsheet.

    fetch(role, place, site) and getter(url) stand in for the live sites in tests.
    """
    configure_logging(verbose)
    try:
        settings = load_config(config_path)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(f"Could not read the config file: {exc}")
        return 1

    seen = load_seen_memory(settings.seen_file)
    failure_log: dict[str, dict[str, int]] = {}
    # A stand-in getter means this run is a test or an offline replay.
    # The live search still waits between requests.
    def _no_pause(_seconds: float) -> None:
        return None

    with bind_candidate(settings.candidate):
        if getter is None:
            board_rows, board_failures = collect_board_listings(
                settings, failure_log=failure_log
            )
        else:
            board_rows, board_failures = collect_board_listings(
                settings, pause=_no_pause, getter=getter, failure_log=failure_log
            )
        aggregator_rows: list[dict] = []
        aggregator_failures = 0
        if settings.sites:

            def run_fetch(role, place, site):
                if fetch is not None:
                    return fetch(role, place, site)
                return fetch_listings(settings, role, place, site, verbose=verbose)

            aggregator_rows, aggregator_failures = collect_listings(
                settings,
                run_fetch,
                pause=time.sleep if getter is None else _no_pause,
                failure_log=failure_log,
            )
    # Dedupe again across company pages, remote boards, and Indeed/LinkedIn.
    # The clock in config.yaml, or the computer's own timezone when that is blank.
    run_at = _clock_now(settings.timezone)
    rows = dedupe(board_rows + aggregator_rows)
    rows = sort_rows(apply_new_flags(rows, seen, today=run_at.date()))
    rows = hide_poor_fits(rows, settings.candidate)
    failures = board_failures + aggregator_failures
    searches = len(_search_pairs(settings))
    company_count = 0
    if settings.company_pages_enabled:
        from boards import select_companies

        company_count = len(select_companies(settings.companies or [], settings.roles))
    attempts = searches + company_count
    attempts += len(settings.remote_boards or [])
    attempts += len(getattr(settings, "job_boards", None) or [])
    if attempts and failures == attempts:
        print(
            "Nothing was downloaded (no internet?). "
            f"Your previous results in {settings.output_dir} were kept."
        )
        return 1
    excel_path = write_outputs(
        rows,
        settings.csv_path,
        settings.excel_path,
        place_names=[place.name for place in settings.places],
    )
    seen.remember(rows, run_at.date())
    save_seen_memory(settings.seen_file, seen)

    new_csv = settings.output_dir / "new_jobs.csv"
    last_run = settings.output_dir / "last_run.json"
    summary = write_daily_files(rows, new_csv, last_run, run_at, failure_log)
    print()
    print(f"Saved {len(rows)} listings ({summary['new_listings']} new).")
    failed = (summary.get("failures") or {}).get("total") or 0
    if failed:
        print(f"Failed searches: {failed}. Details are in {last_run}.")
    print(f"Excel: {excel_path}")
    print(f"CSV:   {settings.csv_path}")
    announce_links(links_for_settings(settings))
    print(f"New since last run: {new_csv}")
    print(f"Run summary: {last_run}")
    if not rows:
        print(
            "No listings came back. Try a broader role, add a company in "
            "config.yaml, or raise posted_within_days."
        )
        return 0
    _save_description_cache(settings, rows)
    if not shortlist_enabled:
        print("Shortlist is off for this run.")
        print(f"Full search: {settings.excel_path}")
        return 0
    # A stand-in fetch or getter means this is a test. Do not call LinkedIn.
    allow_network = fetch is None and getter is None and not skip_fetch
    if not _write_shortlist(settings, rows, allow_network=allow_network):
        return 1
    return 0


def _save_description_cache(settings: Settings, rows: list[dict]) -> None:
    """Keep full posting text beside the spreadsheet so --shortlist can score it."""
    from shortlist import load_cache, output_paths, remember_full_descriptions, save_cache

    _workbook, _funnel_json, _funnel_log, cache_path = output_paths(settings.csv_path)
    cache = load_cache(cache_path)
    if remember_full_descriptions(rows, cache):
        save_cache(cache_path, cache)


def _write_shortlist(settings: Settings, rows: list[dict], *, allow_network: bool) -> bool:
    """Write output/shortlist.xlsx. Returns False when that file could not be written."""
    from shortlist import load_rules, output_paths, run_shortlist

    overlay = dict(settings.shortlist or {"enabled": True})
    if overlay.get("enabled", True) is False:
        print("Shortlist is off (shortlist.enabled is false in config.yaml).")
        return True
    overlay.setdefault("snippet_characters", settings.snippet_characters)
    overlay.setdefault("pause_seconds", settings.pause_seconds)
    try:
        rules = load_rules(overlay)
    except ValueError as exc:
        print(f"Could not read the shortlist settings: {exc}")
        return False
    roles = list(settings.roles)
    for phrases in (settings.title_keywords or {}).values():
        roles.extend(phrases)
    workbook, funnel_json, funnel_log, cache_path = output_paths(settings.csv_path)
    try:
        run_shortlist(
            rows,
            rules,
            output_path=workbook,
            funnel_json=funnel_json,
            funnel_log=funnel_log,
            cache_path=cache_path,
            roles=roles,
            get=None if not allow_network else _network_get,
            skip_fetch=not allow_network,
            spoken_languages=settings.candidate.languages,
            strict_fit=settings.candidate.strict,
        )
    except Exception as exc:
        print(f"The shortlist could not be written: {exc}")
        print(f"The full search was still saved in {settings.excel_path}.")
        return False
    print(f"Full search: {settings.excel_path}")
    return True


def _network_get(url: str):
    from shortlist import default_get

    return default_get(url)


def main(argv: list[str] | None = None) -> int:
    """Load the config, search, and write the spreadsheet. Returns a status code."""
    problem = python_version_problem(sys.version_info)
    if problem:
        print(problem)
        return 1

    project_dir = Path(__file__).resolve().parent
    from cv.presets import list_presets

    known_formats = ", ".join(list_presets())
    parser = argparse.ArgumentParser(
        description="Collect job listings into a CSV file and an Excel file."
    )
    parser.add_argument(
        "--config",
        default=str(project_dir / "config.yaml"),
        help="Path to the settings file. The default is config.yaml next to this script.",
    )
    parser.add_argument(
        "--setup",
        action="store_true",
        help="Answer a few questions and write config.yaml.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Show detailed messages from the job sites. Leave this off for a normal run.",
    )
    parser.add_argument(
        "--cv",
        metavar="ROW_OR_URL",
        help=(
            "Write a CV for one saved job. Pass the row number (1 is the first job) "
            "or the job URL. Uses profile/cv_profile.yaml."
        ),
    )
    parser.add_argument(
        "--format",
        default=None,
        help=(
            "CV preset. Known formats: "
            f"{known_formats}. "
            "When this is omitted, the job location picks one."
        ),
    )
    parser.add_argument(
        "--cv-interview",
        action="store_true",
        help=(
            "Answer plain questions and write profile/cv_profile.yaml from what you type. "
            "Nothing is invented."
        ),
    )
    parser.add_argument(
        "--jobs",
        default=None,
        help="Jobs CSV to read. The default is output/jobs.csv.",
    )
    parser.add_argument(
        "--profile",
        default=None,
        help="CV profile YAML. The default is profile/cv_profile.yaml.",
    )
    parser.add_argument(
        "--cv-dir",
        default=None,
        help="Folder for the generated CV. The default is output/cv.",
    )
    parser.add_argument(
        "--cv-date",
        default=None,
        help="Date in the file name, YYYY-MM-DD. The default is today.",
    )
    parser.add_argument(
        "--cover-letter",
        action="store_true",
        help="Also write a cover-letter skeleton next to the CV.",
    )
    parser.add_argument(
        "--menu",
        action="store_true",
        help="Ask whether to search or make a CV. A double-click does this when a terminal is open.",
    )
    parser.add_argument(
        "--shortlist",
        action="store_true",
        help=(
            "Only build the shortlist from a jobs file you already have. "
            "Does not search again. Uses --jobs, or output/jobs.csv."
        ),
    )
    parser.add_argument(
        "--no-shortlist",
        action="store_true",
        help="Search, but do not build the shortlist.",
    )
    parser.add_argument(
        "--skip-fetch",
        action="store_true",
        help="Build the shortlist from the saved descriptions only. Does not open LinkedIn.",
    )
    parser.add_argument(
        "--cache",
        default=None,
        help="Description cache JSON. The default is output/description_cache.json next to the jobs file.",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Where to write shortlist.xlsx when using --shortlist. The default is next to the jobs file.",
    )
    try:
        args = parser.parse_args(argv)
        if args.shortlist and args.no_shortlist:
            print("Choose either --shortlist or --no-shortlist, not both.")
            return 1
        if args.shortlist:
            return _run_shortlist_only(args, project_dir)
        if args.cv_interview:
            return _run_interview(args, project_dir)
        if args.cv:
            return _run_cv(args, project_dir)
        if _offer_menu(argv, args):
            return _run_menu(args, project_dir)
        config_path = Path(args.config)
        if args.setup or not config_path.exists():
            if not config_path.exists():
                print(
                    "There is no config.yaml yet. Answer a few questions and one will be created."
                )
            return setup_wizard.run_wizard(
                config_path,
                run_search=lambda path: _run_search(
                    Path(path),
                    verbose=args.verbose,
                    shortlist_enabled=not args.no_shortlist,
                    skip_fetch=args.skip_fetch,
                ),
            )
        return _run_search(
            config_path,
            verbose=args.verbose,
            shortlist_enabled=not args.no_shortlist,
            skip_fetch=args.skip_fetch,
        )
    except KeyboardInterrupt:
        print("Stopped. Results collected so far were not saved.")
        return 130


def _offer_menu(argv, args) -> bool:
    """Ask what to do on a double-click. A scheduled run has no terminal, so it searches."""
    if args.cv or args.setup or args.cv_interview:
        return False
    if args.menu:
        return True
    if argv is not None:
        return False
    if not sys.stdin.isatty():
        return False
    return Path(args.config).exists()


def _cv_paths(args, project_dir: Path):
    jobs = Path(args.jobs) if args.jobs else project_dir / "output" / "jobs.csv"
    profile = Path(args.profile) if args.profile else project_dir / "profile" / "cv_profile.yaml"
    folder = Path(args.cv_dir) if args.cv_dir else project_dir / "output" / "cv"
    on_date = date.fromisoformat(args.cv_date) if args.cv_date else None
    return jobs, profile, folder, on_date


def _run_shortlist_only(args, project_dir: Path) -> int:
    """Build the shortlist from a jobs file that is already on disk."""
    from shortlist import load_rules, output_paths, read_jobs, run_shortlist

    config_path = Path(args.config)
    settings = None
    if config_path.exists():
        try:
            settings = load_config(config_path)
        except (OSError, ValueError, yaml.YAMLError) as exc:
            print(f"Could not read the config file: {exc}")
            return 1
    if args.jobs:
        jobs_path = Path(args.jobs)
    elif settings is not None:
        jobs_path = settings.csv_path
    else:
        jobs_path = project_dir / "output" / "jobs.csv"
    try:
        rows = read_jobs(jobs_path)
    except (OSError, ValueError) as exc:
        print(f"Could not read the jobs file: {exc}")
        return 1
    if not rows:
        print(f"No listings in {jobs_path}.")
        return 1
    overlay = dict(settings.shortlist) if settings is not None else {"enabled": True}
    if settings is not None:
        overlay.setdefault("snippet_characters", settings.snippet_characters)
        overlay.setdefault("pause_seconds", settings.pause_seconds)
    # An explicit run builds the list even when the config turned it off.
    overlay["enabled"] = True
    try:
        rules = load_rules(overlay)
    except ValueError as exc:
        print(f"Could not read the shortlist settings: {exc}")
        return 1
    roles = []
    if settings is not None:
        roles.extend(settings.roles)
        for phrases in (settings.title_keywords or {}).values():
            roles.extend(phrases)
    workbook, funnel_json, funnel_log, cache_path = output_paths(jobs_path)
    if args.output:
        workbook = Path(args.output)
        funnel_json = workbook.with_name("shortlist-funnel.json")
        funnel_log = workbook.with_name("shortlist-funnel.log")
    if args.cache:
        cache_path = Path(args.cache)
    try:
        spoken = None if settings is None else settings.candidate.languages
        strict = False if settings is None else settings.candidate.strict
        run_shortlist(
            rows,
            rules,
            output_path=workbook,
            funnel_json=funnel_json,
            funnel_log=funnel_log,
            cache_path=cache_path,
            roles=roles,
            get=None if args.skip_fetch else _network_get,
            skip_fetch=args.skip_fetch,
            spoken_languages=spoken,
            strict_fit=strict,
        )
    except Exception as exc:
        print(f"The shortlist could not be written: {exc}")
        return 1
    return 0


def _run_interview(args, project_dir: Path) -> int:
    _jobs, profile, _folder, _on_date = _cv_paths(args, project_dir)
    try:
        from cv.interview import run_interview
    except ModuleNotFoundError as exc:
        print(
            "Could not load the CV generator "
            f"({exc}). Install the tools with: pip install -r requirements.txt"
        )
        return 1
    return run_interview(input, print, profile)


def _run_cv(args, project_dir: Path) -> int:
    jobs, profile, folder, on_date = _cv_paths(args, project_dir)
    try:
        from cv.cli import run_cv
    except ModuleNotFoundError as exc:
        print(
            "Could not load the CV generator "
            f"({exc}). Install the tools with: pip install -r requirements.txt"
        )
        return 1
    return run_cv(
        args.cv,
        args.format,
        jobs,
        profile,
        folder,
        cover=args.cover_letter,
        today=on_date,
    )


def _run_menu(args, project_dir: Path) -> int:
    jobs, profile, folder, on_date = _cv_paths(args, project_dir)
    try:
        from cv.wizard import run_launcher_menu
    except ModuleNotFoundError as exc:
        print(
            "Could not load the CV generator "
            f"({exc}). Install the tools with: pip install -r requirements.txt"
        )
        return 1

    def run_search() -> int:
        config_path = Path(args.config)
        if args.setup or not config_path.exists():
            if not config_path.exists():
                print(
                    "There is no config.yaml yet. Answer a few questions and one will be created."
                )
            return setup_wizard.run_wizard(
                config_path,
                run_search=lambda path: _run_search(
                    Path(path),
                    verbose=args.verbose,
                    shortlist_enabled=not args.no_shortlist,
                    skip_fetch=args.skip_fetch,
                ),
            )
        return _run_search(
            config_path,
            verbose=args.verbose,
            shortlist_enabled=not args.no_shortlist,
            skip_fetch=args.skip_fetch,
        )

    return run_launcher_menu(
        input,
        print,
        jobs,
        profile,
        folder,
        run_search,
        today=on_date,
        default_format=args.format,
    )


if __name__ == "__main__":
    sys.exit(main())
