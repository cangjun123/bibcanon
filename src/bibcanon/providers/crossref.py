"""Crossref REST API discovery and DOI verification provider."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from bibcanon.core.normalizer import (
    clean_display_title,
    extract_arxiv_id_from_text,
    extract_doi_from_text,
)
from bibcanon.core.venue_dict import (
    VENUE_BY_ID,
    get_canonical_venue_id,
    is_preprint_venue,
    is_workshop_venue,
    match_venue_entry,
)
from bibcanon.models import CandidateRecord, VenueTier
from bibcanon.providers.base import RateLimitedHttpClient

_BOOK_SERIES_CONTAINER_RE = re.compile(
    r"^(?:"
    r"lecture\s+notes\s+in\b|"
    r"communications\s+in\s+computer\s+and\s+information\s+science\b|"
    r"advances\s+in\s+intelligent\s+systems\s+and\s+computing\b|"
    r"studies\s+in\s+computational\s+intelligence\b|"
    r"ifip\s+advances\s+in\s+information\b|"
    r"smart\s+innovation,\s*systems\s+and\s+technologies\b"
    r")",
    re.IGNORECASE,
)


def _extract_crossref_year(item: dict[str, Any]) -> int | None:
    for date_key in ("published-print", "published-online", "published", "issued"):
        node = item.get(date_key)
        if isinstance(node, dict):
            parts = node.get("date-parts")
            if isinstance(parts, list) and parts and isinstance(parts[0], list) and parts[0]:
                yr = parts[0][0]
                if isinstance(yr, int) and 1900 <= yr <= 2100:
                    return yr
    return None


def _select_crossref_venue(
    containers: Any,
    event: Any,
    cr_type: str,
) -> tuple[str, str | None]:
    """Select the most specific conference/journal title from Crossref container-title list.

    For Springer LNCS / CCIS chapters, Crossref puts the generic book series first
    (e.g. ['Lecture Notes in Computer Science', 'Computer Vision – ECCV 2020']).
    """
    clean_containers = (
        [str(c).strip() for c in containers if str(c).strip()]
        if isinstance(containers, list)
        else []
    )
    event_name = str(event.get("name", "")).strip() if isinstance(event, dict) else ""

    series_titles = [c for c in clean_containers if _BOOK_SERIES_CONTAINER_RE.search(c)]
    specific_titles = [c for c in clean_containers if not _BOOK_SERIES_CONTAINER_RE.search(c)]
    series_name = series_titles[0] if series_titles else None

    low_type = cr_type.lower()
    if specific_titles:
        if low_type in {"book-chapter", "proceedings-article"}:
            for candidate_t in specific_titles:
                if is_workshop_venue(candidate_t):
                    return candidate_t, series_name
                mv = match_venue_entry(candidate_t)
                if mv and mv.tier != "JOURNAL":
                    return candidate_t, series_name
        return specific_titles[0], series_name

    if event_name:
        return event_name, series_name
    if clean_containers:
        return clean_containers[0], None
    return "", None


def _classify_crossref_tier(cr_type: str, venue: str, doi: str | None) -> VenueTier:
    low_type = cr_type.lower()
    if low_type == "posted-content" or is_preprint_venue(venue):
        return "PREPRINT"
    if doi and doi.lower().startswith("10.48550/arxiv."):
        return "PREPRINT"
    if is_workshop_venue(venue):
        return "WORKSHOP"
    if low_type in {"proceedings-article", "book-chapter"}:
        matched_conf = match_venue_entry(venue)
        if matched_conf and matched_conf.tier != "JOURNAL":
            return matched_conf.tier
        return "MAIN_CONF"
    matched = match_venue_entry(venue)
    if matched:
        return matched.tier
    if low_type == "journal-article":
        return "JOURNAL"
    return "MAIN_CONF" if doi else "PREPRINT"


def parse_crossref_item(item: dict[str, Any]) -> CandidateRecord | None:
    """Convert a Crossref Works JSON item into a CandidateRecord."""
    titles = item.get("title") or []
    raw_title = str(titles[0]).strip() if isinstance(titles, list) and titles else ""
    if not raw_title:
        return None
    subtitles = item.get("subtitle") or []
    raw_subtitle = (
        str(subtitles[0]).strip() if isinstance(subtitles, list) and subtitles else ""
    )
    if raw_subtitle and raw_subtitle.lower() not in raw_title.lower():
        sep = " " if raw_title.endswith((":", "?", "!")) else ": "
        raw_title = f"{raw_title}{sep}{raw_subtitle}"
    title = clean_display_title(raw_title)

    authors: list[str] = []
    for a in item.get("author") or []:
        if not isinstance(a, dict):
            continue
        given = str(a.get("given", "")).strip()
        family = str(a.get("family", "")).strip()
        full = f"{given} {family}".strip() if (given or family) else str(a.get("name", "")).strip()
        if full:
            authors.append(full)

    cr_type = str(item.get("type", "")).strip()
    venue, series_name = _select_crossref_venue(
        item.get("container-title"), item.get("event"), cr_type
    )

    year = _extract_crossref_year(item)
    raw_doi = str(item.get("DOI", "")).strip()
    doi = extract_doi_from_text(raw_doi)
    arxiv_id = extract_arxiv_id_from_text(raw_doi)

    tier = _classify_crossref_tier(cr_type, venue, doi)
    canonical_vid = get_canonical_venue_id(venue) if tier != "PREPRINT" else None
    if (
        tier in {"MAIN_CONF", "WORKSHOP"}
        and canonical_vid
        and canonical_vid in VENUE_BY_ID
        and VENUE_BY_ID[canonical_vid].tier == "JOURNAL"
    ):
        # Avoid mapping a Springer LNCS book volume titled "Pattern Recognition" to Elsevier's PR journal
        canonical_vid = None

    ee_urls: list[str] = []
    if item.get("URL"):
        ee_urls.append(str(item["URL"]).strip())
    for link in item.get("link") or []:
        if isinstance(link, dict) and link.get("URL"):
            u = str(link["URL"]).strip()
            if u not in ee_urls:
                ee_urls.append(u)

    entry_type = "misc"
    if cr_type.lower() in {"book", "monograph", "reference-book", "edited-book"}:
        entry_type = "book"
    elif tier == "JOURNAL":
        entry_type = "article"
    elif tier in {"MAIN_CONF", "WORKSHOP"}:
        entry_type = "inproceedings"

    extra: dict[str, Any] = {"type": cr_type}
    for k in ("page", "article-number", "volume", "issue", "publisher"):
        if item.get(k):
            extra[k] = str(item[k]).strip()
    if venue:
        extra["container-title"] = venue
    if series_name:
        extra["series"] = series_name
    if isinstance(item.get("ISBN"), list) and item["ISBN"]:
        extra["isbn"] = str(item["ISBN"][0]).strip()
    if isinstance(item.get("ISSN"), list) and item["ISSN"]:
        extra["issn"] = str(item["ISSN"][0]).strip()

    return CandidateRecord(
        source_discovery="crossref",
        venue_tier=tier,
        canonical_venue_id=canonical_vid,
        matched_title=title,
        matched_authors=authors,
        matched_year=year,
        matched_venue=venue or None,
        doi=doi,
        arxiv_id=arxiv_id,
        url=f"https://doi.org/{doi}" if doi else (ee_urls[0] if ee_urls else None),
        ee_urls=ee_urls,
        crossref_extra=extra,
        entry_type=entry_type,
    )


async def lookup_crossref_doi(
    client: RateLimitedHttpClient,
    doi: str,
) -> tuple[CandidateRecord | None, bool]:
    """Lookup a specific DOI in Crossref. Returns (candidate, is_404)."""
    clean_doi = extract_doi_from_text(doi)
    if not clean_doi:
        return None, False

    encoded = quote(clean_doi, safe="")
    params: dict[str, str | int] = {}
    if client.config.polite_email.strip():
        params["mailto"] = client.config.polite_email.strip()

    resp = await client.get(
        f"https://api.crossref.org/works/{encoded}",
        params=params or None,
        allow_404=True,
    )
    if resp.status_code == 404:
        return None, True
    if resp.status_code != 200:
        return None, False

    try:
        msg = resp.json().get("message", {})
        if isinstance(msg, dict):
            return parse_crossref_item(msg), False
    except Exception:
        pass
    return None, False


async def search_crossref(
    client: RateLimitedHttpClient,
    title: str,
    first_author: str | None = None,
    rows: int = 5,
) -> list[CandidateRecord]:
    """Query Crossref Works API by title and optional first author surname."""
    clean_t = clean_display_title(title)
    if not clean_t:
        return []

    query = f"{clean_t} {first_author}".strip() if first_author else clean_t
    params: dict[str, str | int] = {
        "query.bibliographic": query,
        "rows": rows,
    }
    if client.config.polite_email.strip():
        params["mailto"] = client.config.polite_email.strip()

    resp = await client.get("https://api.crossref.org/works", params=params)
    if resp.status_code != 200:
        return []

    try:
        items = resp.json().get("message", {}).get("items", [])
    except Exception:
        return []

    results: list[CandidateRecord] = []
    for item in items:
        if isinstance(item, dict):
            cand = parse_crossref_item(item)
            if cand is not None:
                results.append(cand)
    return results
