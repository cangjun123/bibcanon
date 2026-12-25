"""arXiv Query API discovery provider and official @misc BibTeX adapter."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET

from bibcanon.core.bib_parser import parse_single_bibtex_block
from bibcanon.core.formatter import sanitize_publisher_fields
from bibcanon.core.normalizer import (
    clean_display_title,
    extract_arxiv_id_from_text,
    extract_doi_from_text,
)
from bibcanon.core.venue_dict import get_canonical_venue_id, is_workshop_venue, match_venue_entry
from bibcanon.models import CandidateRecord
from bibcanon.providers.base import RateLimitedHttpClient

_ATOM_NS = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
_COMMENT_ACCEPTED_RE = re.compile(
    r"(?<!not\s)(?<!never\s)\b(?:"
    r"accepted|published|to\s+appear|appeared|presented|camera[\s\-]+ready"
    r")\b([^.;\n]{1,100})",
    re.IGNORECASE,
)
_COMMENT_REJECT_RE = re.compile(
    r"\b(?:submitted|under\s+review|in\s+submission|withdrawn|rejected)\b",
    re.IGNORECASE,
)
_COMMENT_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")


def _extract_venue_from_arxiv_comment(comment: str) -> tuple[str, int | None] | None:
    """Extract an explicitly accepted/published venue and optional year from <arxiv:comment>."""
    if not comment:
        return None
    flat = re.sub(r"\s+", " ", comment).strip()
    for m in _COMMENT_ACCEPTED_RE.finditer(flat):
        clause = m.group(0).strip()
        if _COMMENT_REJECT_RE.search(clause):
            continue
        if not (is_workshop_venue(clause) or match_venue_entry(clause) is not None):
            continue
        yr_m = _COMMENT_YEAR_RE.search(clause)
        yr = int(yr_m.group(1)) if yr_m else None
        # Clean leading verb boilerplate to obtain a concise venue string
        tail = re.sub(
            r"^(?:accepted|published|to\s+appear|appeared|presented|camera[\s\-]+ready)"
            r"(?:\s+as\s+(?:a|an)\s+[\w\-]+\s+paper)?\s*(?:at|in|to|for|by|:)?\s*",
            "",
            clause,
            flags=re.IGNORECASE,
        ).strip(" ,:-")
        return (tail or clause), yr
    return None


def _parse_arxiv_atom_feed(xml_text: str) -> list[CandidateRecord]:
    """Parse Atom XML returned by export.arxiv.org/api/query."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []

    records: list[CandidateRecord] = []
    for entry in root.findall("atom:entry", _ATOM_NS):
        id_text = (entry.findtext("atom:id", default="", namespaces=_ATOM_NS) or "").strip()
        raw_title = (entry.findtext("atom:title", default="", namespaces=_ATOM_NS) or "").strip()
        # arXiv returns an error entry with title "Error" when id_list is malformed
        if not raw_title or raw_title.lower() == "error":
            continue
        title = clean_display_title(re.sub(r"\s+", " ", raw_title))
        arxiv_id = extract_arxiv_id_from_text(id_text)
        if not arxiv_id:
            continue

        authors: list[str] = []
        for author_el in entry.findall("atom:author", _ATOM_NS):
            name = (author_el.findtext("atom:name", default="", namespaces=_ATOM_NS) or "").strip()
            if name:
                authors.append(name)

        published = (entry.findtext("atom:published", default="", namespaces=_ATOM_NS) or "").strip()
        year = int(published[:4]) if len(published) >= 4 and published[:4].isdigit() else None

        primary_cat_el = entry.find("arxiv:primary_category", _ATOM_NS)
        primary_class = (
            primary_cat_el.attrib.get("term", "").strip()
            if primary_cat_el is not None
            else ""
        )

        arxiv_doi_raw = (
            entry.findtext("arxiv:doi", default="", namespaces=_ATOM_NS) or ""
        ).strip()
        journal_ref = (
            entry.findtext("arxiv:journal_ref", default="", namespaces=_ATOM_NS) or ""
        ).strip()
        comment_text = (
            entry.findtext("arxiv:comment", default="", namespaces=_ATOM_NS) or ""
        ).strip()
        pub_doi = extract_doi_from_text(arxiv_doi_raw)
        comment_venue_info = (
            _extract_venue_from_arxiv_comment(comment_text) if not journal_ref else None
        )

        abs_url = f"https://arxiv.org/abs/{arxiv_id}"
        preprint_fields: dict[str, str] = {
            "title": title,
            "author": " and ".join(authors),
            "year": str(year) if year else "",
            "eprint": arxiv_id,
            "archivePrefix": "arXiv",
            "url": abs_url,
        }
        if primary_class:
            preprint_fields["primaryClass"] = primary_class

        records.append(
            CandidateRecord(
                source_discovery="arxiv",
                bibtex_origin="arXiv Official",
                venue_tier="PREPRINT",
                canonical_venue_id=None,
                matched_title=title,
                matched_authors=authors,
                matched_year=year,
                matched_venue=f"arXiv:{arxiv_id}",
                doi=None,
                arxiv_id=arxiv_id,
                url=abs_url,
                ee_urls=[abs_url],
                crossref_extra={"primaryClass": primary_class} if primary_class else {},
                entry_type="misc",
                raw_publisher_fields={k: v for k, v in preprint_fields.items() if v},
            )
        )

        # If arXiv entry explicitly carries a formal published DOI, journal_ref, or accepted comment, emit a formal candidate
        effective_venue = journal_ref or (comment_venue_info[0] if comment_venue_info else "")
        effective_year = (
            comment_venue_info[1]
            if (comment_venue_info and comment_venue_info[1] is not None)
            else year
        )
        if pub_doi or effective_venue:
            tier = "MAIN_CONF"
            if effective_venue:
                if is_workshop_venue(effective_venue):
                    tier = "WORKSHOP"
                else:
                    mv = match_venue_entry(effective_venue)
                    if mv:
                        tier = mv.tier
            records.append(
                CandidateRecord(
                    source_discovery="arxiv",
                    venue_tier=tier,
                    canonical_venue_id=(
                        get_canonical_venue_id(effective_venue) if effective_venue else None
                    ),
                    matched_title=title,
                    matched_authors=authors,
                    matched_year=effective_year,
                    matched_venue=effective_venue or None,
                    doi=pub_doi,
                    arxiv_id=arxiv_id,
                    url=f"https://doi.org/{pub_doi}" if pub_doi else abs_url,
                    ee_urls=[f"https://doi.org/{pub_doi}"] if pub_doi else [],
                    entry_type="article" if tier == "JOURNAL" else "inproceedings",
                )
            )

    return records


async def lookup_arxiv_by_id(
    client: RateLimitedHttpClient,
    arxiv_id: str,
) -> tuple[list[CandidateRecord], bool]:
    """Lookup a specific arXiv ID. Returns (candidates, is_invalid_id)."""
    clean_id = extract_arxiv_id_from_text(arxiv_id) or arxiv_id.strip()
    if not clean_id:
        return [], False

    resp = await client.get(
        "https://export.arxiv.org/api/query",
        params={"id_list": clean_id},
        allow_404=True,
    )
    if resp.status_code in {400, 404}:
        return [], True
    if resp.status_code != 200:
        return [], False

    cands = _parse_arxiv_atom_feed(resp.text)
    if not cands:
        return [], True
    return cands, False


async def search_arxiv_by_title(
    client: RateLimitedHttpClient,
    title: str,
    max_results: int = 5,
) -> list[CandidateRecord]:
    """Search arXiv API by exact/phrase title."""
    clean_t = clean_display_title(title)
    if not clean_t:
        return []
    # Strip double quotes inside query phrase
    safe_t = clean_t.replace('"', " ").strip()
    resp = await client.get(
        "https://export.arxiv.org/api/query",
        params={"search_query": f'ti:"{safe_t}"', "max_results": max_results},
    )
    if resp.status_code != 200:
        return []
    return _parse_arxiv_atom_feed(resp.text)


async def fetch_arxiv_official_bibtex(
    client: RateLimitedHttpClient,
    arxiv_id: str,
    fallback_fields: dict[str, str] | None = None,
    noise_blacklist: list[str] | None = None,
) -> tuple[str, dict[str, str]] | None:
    """Fetch official @misc BibTeX from https://arxiv.org/bibtex/{arxiv_id} (Adapter 6)."""
    clean_id = extract_arxiv_id_from_text(arxiv_id) or arxiv_id.strip()
    if not clean_id:
        return None

    resp = await client.get(f"https://arxiv.org/bibtex/{clean_id}", allow_404=True)
    if resp.status_code == 200 and "@" in resp.text:
        _, _, raw_fields = parse_single_bibtex_block(resp.text)
        cleaned = sanitize_publisher_fields(raw_fields, noise_blacklist=noise_blacklist)
        if cleaned.get("title"):
            # Preserve v1 initial release year when arxiv.org/bibtex drifted to a later revision year (e.g. 1312.6114 v11 -> 2022)
            fb_year = str((fallback_fields or {}).get("year") or "").strip()
            bib_year = str(cleaned.get("year") or "").strip()
            if fb_year.isdigit() and bib_year.isdigit() and int(bib_year) > int(fb_year):
                cleaned["year"] = fb_year
            cleaned.setdefault("eprint", clean_id)
            cleaned.setdefault("archivePrefix", "arXiv")
            cleaned.setdefault("url", f"https://arxiv.org/abs/{clean_id}")
            return "misc", cleaned

    if fallback_fields and fallback_fields.get("title"):
        fb = dict(fallback_fields)
        fb.setdefault("eprint", clean_id)
        fb.setdefault("archivePrefix", "arXiv")
        fb.setdefault("url", f"https://arxiv.org/abs/{clean_id}")
        return "misc", fb

    return None
