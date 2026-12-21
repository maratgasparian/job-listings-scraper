"""Turn raw job postings into clean spreadsheet rows.

This file does not talk to Indeed or LinkedIn. It only cleans text,
drops duplicate links, and decides which rows are new.
"""

from __future__ import annotations

import html
import re
from urllib.parse import parse_qsl, urlsplit, urlunsplit, urlencode

from enrichment import describe_posting
from matching import normalise, phrase_matches
from regions import classify_place, excluded_region

__all__ = [
    "OUTPUT_FIELDS",
    "apply_new_flags",
    "classify_place",
    "clean_text",
    "company_name_key",
    "dedupe",
    "excluded_region",
    "identity_keys",
    "listing_key",
    "plain_text",
    "roles_for_title",
    "row_from_hit",
    "snippet",
    "sort_rows",
    "title_is_excluded",
    "title_is_relevant",
]


# The spreadsheet columns, in order. The first name is the key used in code.
# The second name is the heading a person sees in Excel.
OUTPUT_FIELDS = [
    ("is_new", "New since last run"),
    ("title", "Title"),
    ("company", "Company"),
    ("location", "Location"),
    ("date_posted", "Date posted"),
    ("source", "Source"),
    ("source_type", "Source type"),
    ("url", "URL"),
    ("description", "Description"),
    ("role_searched", "Role searched"),
    ("place_searched", "Place searched"),
    ("salary", "Salary"),
    ("job_type", "Job type"),
    ("is_remote", "Remote"),
    ("level", "Level"),
    ("languages", "Languages"),
    ("visa", "Visa"),
    ("visa_fit", "Visa fit"),
    ("language_fit", "Language fit"),
]


def _missing(value: object) -> bool:
    """True for None and for the NaN value pandas uses for empty cells."""
    return value is None or (isinstance(value, float) and value != value)


def clean_text(value: object) -> str:
    """A single-line string, or a blank string when the site sent nothing."""
    if _missing(value):
        return ""
    text = str(value).strip()
    if text.lower() in {"nan", "none", "nat"}:
        return ""
    return text


# A real tag, or a comment. "5 < 10" is a comparison, not a tag.
_HTML_TAG = re.compile(r"(?is)<!--.*?-->|</?[a-z][a-z0-9]*\b[^<>]*>")


def plain_text(value: object) -> str:
    """Plain posting text with HTML and Markdown flattened, not shortened."""
    text = clean_text(value)
    if not text:
        return ""
    text = html.unescape(text)
    text = _HTML_TAG.sub(" ", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = text.replace("**", "").replace("__", "")
    return re.sub(r"\s+", " ", text).strip()


def snippet(value: object, limit: int = 280) -> str:
    """A short plain-text preview of a job description.

    Job sites send HTML or Markdown. Excel is easier to scan when that
    is flattened to one paragraph and cut on a word boundary. Entities
    such as ``&amp;`` are decoded. A comparison such as ``5 < 10`` is kept.
    """
    text = plain_text(value)
    if len(text) <= limit:
        return text
    # Keep one character free for the ellipsis, and don't cut mid-word
    # when the cut lands in the middle of a word.
    window = text[: max(limit - 1, 1)]
    if len(text) > len(window) and text[len(window)] != " " and " " in window:
        window = window.rsplit(" ", 1)[0]
    return window.rstrip() + "…"


def date_text(value: object) -> str:
    """YYYY-MM-DD, or blank when the site did not give a date."""
    if _missing(value):
        return ""
    if hasattr(value, "isoformat"):
        return value.isoformat()[:10]
    text = clean_text(value)
    return text[:10]


_TRACKING_KEYS = {"refid", "trackingid", "trk"}


def _is_tracking_param(key: str) -> bool:
    folded = key.casefold()
    return folded.startswith("utm_") or folded in _TRACKING_KEYS


def normalize_url(url: object) -> str:
    """The same link written the same way, so duplicates can be spotted.

    Fragments (#apply) and a trailing slash are ignored. Only the scheme
    and host are lowercased, because a path or query can care about case.
    Tracking parameters (utm_*, refId, trackingId, trk) are dropped.
    The rest of the query is kept, because Indeed puts the job id there (?jk=...).
    """
    text = clean_text(url)
    if not text:
        return ""
    bare = text.split("#", 1)[0].rstrip("/")
    parts = urlsplit(bare)
    if not parts.scheme or not parts.hostname:
        return bare
    host = parts.hostname.lower()
    if parts.port:
        host = f"{host}:{parts.port}"
    pairs = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not _is_tracking_param(key)
    ]
    return urlunsplit((parts.scheme.lower(), host, parts.path.rstrip("/"), urlencode(pairs), ""))


# Least crowded source wins when the same role is posted in more than one place.
# The same names as config.KNOWN_SOURCES and boards.py. "job board" used to be
# stored here as "startup board", so those rows lost to Indeed and LinkedIn.
SOURCE_RANK = {
    "company site": 0,
    "job board": 1,
    "remote board": 2,
    "aggregator": 3,
}

# Words that are not part of a company name. "Satispay S.r.l." and "Satispay"
# are the same employer.
_COMPANY_SUFFIXES = (
    "srl",
    "spa",
    "ltd",
    "limited",
    "inc",
    "gmbh",
    "sas",
    "bv",
    "se",
    "plc",
    "llc",
    "ag",
)


def _words(value: object) -> str:
    return " ".join(clean_text(value).lower().split())


def company_name_key(value: object) -> str:
    """Lowercase company name without legal suffixes or punctuation."""
    text = _words(value).replace(".", "")
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    parts = [part for part in text.split() if part not in _COMPANY_SUFFIXES]
    return " ".join(parts)


def _match_words(value: object) -> str:
    """Title or city words with accents and hyphens folded away."""
    words = []
    for token in normalise(value):
        word = token[:-1] if token.endswith("*") else token
        if word:
            words.append(word)
    return " ".join(words)


def city_key(location: object) -> str:
    """The first place in a location, such as the city before the comma."""
    text = clean_text(location)
    if not text:
        return ""
    first = re.split(r"[,;/|]", text, maxsplit=1)[0]
    return _match_words(first)


def title_company_key(row: dict) -> str:
    """Same job title at the same company in the same city.

    The website it came from is ignored. A different city stays a different job.
    """
    title = _match_words(row.get("title"))
    company = company_name_key(row.get("company"))
    if not title or not company:
        return ""
    return f"role:{title}|{company}|{city_key(row.get('location'))}"


def listing_key(row: dict) -> str:
    """A stable id for one posting.

    The link is the best id. When a site does not give one, the title,
    company, and location together stand in for it.
    """
    url = normalize_url(row.get("url") or row.get("job_url"))
    if url:
        return "url:" + url
    parts = [
        _words(row.get("title")),
        _words(row.get("company")),
        _words(row.get("location")),
    ]
    return "text:" + "|".join(parts)


def identity_keys(row: dict) -> set[str]:
    """Every id that should count as 'already seen' for this row.

    A merged row remembers the link from each source, plus title, company,
    and city, so the same role is not marked new just because a second site listed it.
    """
    stored = row.get("_keys")
    if stored:
        return set(stored)
    keys = set()
    url = normalize_url(row.get("url") or row.get("job_url"))
    if url:
        keys.add("url:" + url)
    role_key = title_company_key(row)
    if role_key:
        keys.add(role_key)
    if not keys:
        keys.add(listing_key(row))
    return keys


def row_from_hit(hit: dict, role: str, place: str, snippet_characters: int) -> dict | None:
    """Map one result from python-jobspy into a spreadsheet row."""
    title = clean_text(hit.get("title"))
    if not title:
        return None
    described = describe_posting(hit)
    return {
        "title": title,
        "company": clean_text(hit.get("company")),
        "location": clean_text(hit.get("location")),
        "date_posted": date_text(hit.get("date_posted")),
        "source": clean_text(hit.get("source") or hit.get("site")),
        "source_type": clean_text(hit.get("source_type")) or "aggregator",
        "url": clean_text(hit.get("url") or hit.get("job_url")),
        "description": snippet(hit.get("description"), snippet_characters),
        # Kept off the spreadsheet. The shortlist scores this full text.
        "_full_description": plain_text(hit.get("description")),
        "role_searched": role,
        "place_searched": place,
        "salary": described["salary"],
        "salary_min": described["salary_min"],
        "salary_max": described["salary_max"],
        "salary_currency": described["salary_currency"],
        "salary_period": described["salary_period"],
        "job_type": described["job_type"],
        "is_remote": described["is_remote"],
        "level": described["level"],
        "languages": described["languages"],
        "visa": described["visa"],
        "visa_fit": described["visa_fit"],
        "language_fit": described["language_fit"],
    }


def _join_unique(existing: str, extra: str, separator: str) -> str:
    """Append a value that is not already in a joined list."""
    parts = [part.strip() for part in (existing or "").split(separator) if part.strip()]
    for piece in [part.strip() for part in (extra or "").split(separator) if part.strip()]:
        if piece not in parts:
            parts.append(piece)
    return separator.join(parts)


def _merge_rows(current: dict, incoming: dict) -> dict:
    """Keep the less crowded source, and remember both links."""
    current_rank = SOURCE_RANK.get(current.get("source_type") or "aggregator", 9)
    incoming_rank = SOURCE_RANK.get(incoming.get("source_type") or "aggregator", 9)
    if incoming_rank < current_rank:
        winner, other = incoming, current
    else:
        winner, other = current, incoming
    merged = dict(winner)
    merged["role_searched"] = _join_unique(
        winner.get("role_searched", ""), other.get("role_searched", ""), "; "
    )
    merged["place_searched"] = _join_unique(
        winner.get("place_searched", ""), other.get("place_searched", ""), "; "
    )
    merged["source"] = _join_unique(winner.get("source", ""), other.get("source", ""), ", ")
    if len(other.get("description") or "") > len(merged.get("description") or ""):
        merged["description"] = other["description"]
    if len(other.get("_full_description") or "") > len(merged.get("_full_description") or ""):
        merged["_full_description"] = other["_full_description"]
    if not merged.get("date_posted") and other.get("date_posted"):
        merged["date_posted"] = other["date_posted"]
    merged["_keys"] = identity_keys(current) | identity_keys(incoming) | identity_keys(merged)
    return merged


def source_names(row: dict) -> set[str]:
    """Site names on a row, folded, so "Indeed" and "indeed" are one source."""
    return {
        part.strip().casefold()
        for part in str(row.get("source") or "").split(",")
        if part.strip()
    }


def _url_identity(row: dict) -> set[str]:
    found = set()
    for key in row.get("_keys") or []:
        if str(key).startswith("url:"):
            found.add(str(key))
    url = normalize_url(row.get("url") or row.get("job_url"))
    if url:
        found.add("url:" + url)
    return found


def _merge_same_role(current: dict, incoming: dict) -> bool:
    """True when two rows are one posting, not two links on the same site.

    Indeed and LinkedIn use different URLs for the same role, so those still
    merge. Two Indeed URLs with the same title do not.
    """
    current_urls = _url_identity(current)
    incoming_urls = _url_identity(incoming)
    if current_urls and incoming_urls and current_urls.isdisjoint(incoming_urls):
        current_sources = source_names(current)
        incoming_sources = source_names(incoming)
        if current_sources and incoming_sources and incoming_sources <= current_sources:
            return False
    return True


def _index_kept(by_url: dict, by_role: dict, by_text: dict, row: dict, index: int) -> None:
    urls = _url_identity(row)
    for url in urls:
        by_url[url] = index
    role = title_company_key(row)
    if role:
        bucket = by_role.setdefault(role, [])
        if index not in bucket:
            bucket.append(index)
    elif not urls:
        by_text[listing_key(row)] = index


def dedupe(rows: list[dict]) -> list[dict]:
    """Keep one row per link, and merge the same role across different sites.

    The same posting is often found by more than one role, and the same
    role is often listed on Indeed and on the company's own site. The
    company site is kept when both exist, because that is where you apply.
    Two different links on the same site stay as two rows. The same title
    at the same company in another city stays its own row.
    """
    kept: list[dict] = []
    by_url: dict[str, int] = {}
    by_role: dict[str, list[int]] = {}
    by_text: dict[str, int] = {}
    for row in rows:
        urls = _url_identity(row)
        role = title_company_key(row)
        found = next((by_url[url] for url in urls if url in by_url), None)
        if found is None and role:
            for index in by_role.get(role, []):
                if _merge_same_role(kept[index], row):
                    found = index
                    break
        if found is None and not urls and not role:
            found = by_text.get(listing_key(row))
        if found is not None:
            kept[found] = _merge_rows(kept[found], row)
            _index_kept(by_url, by_role, by_text, kept[found], found)
            continue
        stored = dict(row)
        stored["_keys"] = identity_keys(stored)
        index = len(kept)
        kept.append(stored)
        _index_kept(by_url, by_role, by_text, stored, index)
    return kept


def apply_new_flags(rows: list[dict], seen, today=None) -> list[dict]:
    """Mark rows that were not saved on an earlier run.

    A set of keys keeps the previous check: a shared link, or the same
    title and company, means the row is not new. A seen-file memory
    forgets keys past its expiry window, and a different link on the
    same site can still be new.
    """
    flagged = []
    remember = getattr(seen, "row_was_seen", None)
    for row in rows:
        updated = dict(row)
        if remember is not None:
            already = remember(updated, today)
        else:
            already = bool(identity_keys(updated) & seen)
        updated["is_new"] = "no" if already else "yes"
        flagged.append(updated)
    return flagged


def roles_for_title(title: str, roles: list[str], keywords: dict[str, list[str]] | None, require_match: bool) -> list[str]:
    """Which configured roles this title belongs to.

    With the filter off, every searched role is kept.
    With the filter on, a title must match a phrase for that role.
    A role with no phrases is kept. A title can match more than one role.
    """
    if not require_match:
        return list(roles)
    matched = []
    table = keywords or {}
    for role in roles:
        phrases = table.get(role) or []
        if title_is_relevant(title, phrases):
            matched.append(role)
    return matched


def title_is_relevant(title: str, phrases: list[str]) -> bool:
    """True when every word of one phrase appears as a whole word in the title.

    Capitals, accents, and word order are ignored. "hr" does not match
    inside another word. An empty phrase list means "do not filter".
    """
    if not phrases:
        return True
    return any(phrase_matches(title, phrase) for phrase in phrases)


def title_is_excluded(title: str, phrases: list[str]) -> bool:
    """True when the title contains one of the rejected words as a whole word."""
    return any(phrase_matches(title, phrase) for phrase in phrases)


# A merged row can name more than one source type. The best (lowest) tier wins.
_SOURCE_TIER = {
    "company site": 1,
    "job board": 2,
    "remote board": 3,
    "aggregator": 4,
}


def _source_tier(source_type: object) -> int:
    parts = [part.strip() for part in str(source_type or "").split(",") if part.strip()]
    if not parts:
        return 5
    return min(_SOURCE_TIER.get(part, 5) for part in parts)


def _language_blocks(language_fit: str) -> bool:
    return language_fit.startswith("Needs ") or language_fit.startswith("Posting in ")


def fit_group(row: dict) -> int:
    """0 sponsorship and no language blocker, 1 no blocker, 2 a known blocker.

    Blank fit columns, which is what a skipped question writes, are group 1.
    """
    visa = str(row.get("visa_fit") or "")
    language = str(row.get("language_fit") or "")
    if visa == "Says no sponsorship" or _language_blocks(language):
        return 2
    if visa == "Sponsorship mentioned":
        return 0
    return 1


def sort_rows(rows: list[dict]) -> list[dict]:
    """Good fits first, then the previous order, with known blockers last.

    The previous order is new listings, then the less crowded source, then
    the newest date. Skipped visa and language questions leave every row in
    the middle group, so that order does not change.
    """

    def sort_key(row: dict) -> tuple:
        new_first = 0 if row.get("is_new") == "yes" else 1
        tier = _source_tier(row.get("source_type"))
        raw = row.get("date_posted") or ""
        parts = raw.split("-")
        if len(parts) == 3 and all(part.isdigit() for part in parts):
            # Negative numbers so a later date sorts first.
            date_key = tuple(-int(part) for part in parts)
        else:
            date_key = (0, 0, 0)
        return (fit_group(row), new_first, tier, date_key)

    return sorted(rows, key=sort_key)
