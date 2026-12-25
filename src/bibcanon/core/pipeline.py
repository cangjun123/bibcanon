"""Asynchronous verification, routing, caching, and manual paste-merge pipeline."""

from __future__ import annotations

import asyncio
import inspect
import re
from collections.abc import Awaitable, Callable

from bibcanon.adapters.router import (
    enrich_candidate_with_publisher_bibtex,
    render_candidate_variants,
)
from bibcanon.core.bib_parser import parse_single_bibtex_block
from bibcanon.core.dedup import mark_duplicate_entries
from bibcanon.core.formatter import (
    escape_latex_special_outside_math,
    normalize_pages,
    sanitize_publisher_fields,
)
from bibcanon.core.normalizer import (
    build_search_links,
    clean_display_title,
    extract_arxiv_id_from_text,
    extract_author_surnames,
    extract_doi_from_text,
    extract_entry_features,
    extract_year,
    is_template_placeholder,
    normalize_title,
)
from bibcanon.core.scorer import elect_and_classify
from bibcanon.core.venue_dict import (
    get_canonical_venue_id,
    is_preprint_venue,
    is_workshop_venue,
    match_venue_entry,
)
from bibcanon.models import (
    AppConfig,
    AuditWarning,
    CandidateRecord,
    EntryAuditResult,
    ParsedBibDocument,
    ParsedBibEntry,
    VenueTier,
    VerificationStatus,
    WarningCode,
)
from bibcanon.providers.arxiv import lookup_arxiv_by_id, search_arxiv_by_title
from bibcanon.providers.base import RateLimitedHttpClient, UpstreamNetworkError
from bibcanon.providers.crossref import lookup_crossref_doi, search_crossref
from bibcanon.providers.dblp import search_dblp
from bibcanon.providers.openalex import search_openalex
from bibcanon.providers.semantic_scholar import search_semantic_scholar
from bibcanon.storage.cache import BibCache

ProgressCallback = Callable[[EntryAuditResult, int, int], Awaitable[None] | None]

_ACM_ARTICLENO_PAGES_RE = re.compile(
    r"^(\d+)\s*:\s*(\d+)\s*(?:--|[-–—−])\s*(?:\1\s*:\s*)?(\d+)$"
)
_RAW_LINK_KEYS = frozenset({"url", "doi", "pdf", "eprint"})


def _pages_numbers_consistent(orig_pages: str, cand_pages: str) -> bool:
    """Return True if original and candidate page strings denote the same pagination."""
    o_nums = re.findall(r"\d+", orig_pages)
    c_nums = re.findall(r"\d+", cand_pages)
    if not o_nums or not c_nums:
        return normalize_pages(orig_pages) == normalize_pages(cand_pages)
    if o_nums == c_nums:
        return True
    # Old IEEE multi-volume format: orig "956--961" (with volume={2}) vs cand "956--961 Vol. 2"
    if len(o_nums) >= 2 and len(c_nums) >= 2 and o_nums[:2] == c_nums[:2]:
        return True
    # ACM article:page format: orig "205:1--205:14" vs Crossref "1--14"
    if (
        len(o_nums) == 4
        and len(c_nums) == 2
        and o_nums[0] == o_nums[2]
        and [o_nums[1], o_nums[3]] == c_nums
    ):
        return True
    if (
        len(o_nums) == 3
        and len(c_nums) == 2
        and [o_nums[1], o_nums[2]] == c_nums
    ):
        return True
    return False


def _preserve_non_regressive_original_fields(
    parsed_entry: ParsedBibEntry,
    candidates: list[CandidateRecord],
    status: VerificationStatus,
    config: AppConfig,
) -> None:
    """Ensure same-edition publisher candidates never drop pages/articleno/volume already in orig."""
    if status != VerificationStatus.VERIFIED_CANONICAL or not candidates:
        return
    cand0 = candidates[0]
    if cand0.venue_tier == "PREPRINT" or not cand0.raw_publisher_fields:
        return

    orig_f = {
        k.lower(): str(v).strip()
        for k, v in parsed_entry.fields.items()
        if str(v).strip()
    }
    pub_f = dict(cand0.raw_publisher_fields)
    pub_low = {k.lower(): k for k in pub_f}
    mutated = False

    # 1. Preserve original `pages` if upstream adapter (e.g. NeurIPS 2015-2019 / CVF 2020) omitted pages
    if "pages" not in pub_low and "articleno" not in pub_low and orig_f.get("pages"):
        pub_f["pages"] = normalize_pages(orig_f["pages"])
        mutated = True
    # 2. Preserve ACM article-number pagination (e.g. "86:1--86:11") when Crossref dropped article number ("1--11")
    elif "pages" in pub_low and "articleno" not in pub_low and orig_f.get("pages"):
        m_acm = _ACM_ARTICLENO_PAGES_RE.match(orig_f["pages"])
        if m_acm:
            p_key = pub_low["pages"]
            c_nums = re.findall(r"\d+", pub_f[p_key])
            if c_nums == [m_acm.group(2), m_acm.group(3)]:
                pub_f[p_key] = normalize_pages(orig_f["pages"])
                mutated = True

    # 3. Preserve `volume` on conference/journal entries if upstream omitted it and didn't inline it in booktitle
    if "volume" not in pub_low and orig_f.get("volume"):
        vol_val = orig_f["volume"]
        btitle = pub_f.get(pub_low.get("booktitle", ""), "")
        if f" {vol_val}" not in btitle:
            pub_f["volume"] = vol_val
            mutated = True

    if mutated:
        cand0.raw_publisher_fields = pub_f
        render_candidate_variants(cand0, cite_key=parsed_entry.cite_key, config=config)


def _is_original_entry_core_complete(
    parsed_entry: ParsedBibEntry,
    features,
    status: VerificationStatus,
    confidence: float,
    warnings: list[AuditWarning],
    candidates: list[CandidateRecord],
    base_decision: str,
    config: AppConfig,
) -> bool:
    """Return True if a verified original entry already has complete, accurate, LaTeX-clean core metadata.

    Entries passing all checks default to `keep_original` (shown as '已完备') so clean, hand-curated
    bibliographies are not flooded with unnecessary modification suggestions, while keeping the full
    publisher BibTeX available in `candidates[0]` for one-click adoption or compact-mode export.
    """
    if status not in {
        VerificationStatus.VERIFIED_CANONICAL,
        VerificationStatus.VERIFIED_PREPRINT_ONLY,
    }:
        return False
    if confidence < 95.0 or not candidates:
        return False
    if any(w.severity in {"error", "warning"} for w in warnings):
        return False

    orig_f = {
        k.lower(): str(v).strip()
        for k, v in parsed_entry.fields.items()
        if k.lower() not in {"id", "entrytype"} and str(v).strip()
    }
    blacklist = {f.strip().lower() for f in config.noise_field_blacklist}
    if any(k in blacklist for k in orig_f):
        return False

    # LaTeX compilation safety & formatting hygiene
    for k, v in orig_f.items():
        if k not in _RAW_LINK_KEYS and escape_latex_special_outside_math(v) != v:
            return False
    if "pages" in orig_f and normalize_pages(orig_f["pages"]) != orig_f["pages"]:
        return False

    orig_title = orig_f.get("title", "")
    if not orig_title or (orig_title.endswith(".") and not orig_title.endswith("...")):
        return False
    if len(features.normalized_title.split()) >= 3 and orig_title == orig_title.lower():
        return False

    if not orig_f.get("author") or features.has_et_al:
        return False

    # Special keep_original verified cases (e.g., institutional @techreport or cloud non-DOI ICLR)
    if base_decision == "keep_original":
        return bool(features.year)

    cand0 = candidates[0]
    t_score = cand0.score_breakdown.get("title_score", 0.0)
    compact_orig_t = features.normalized_title.replace(" ", "")
    compact_cand_t = normalize_title(cand0.matched_title).replace(" ", "")
    if t_score < 97.5 and not (t_score >= 95.0 and compact_orig_t == compact_cand_t):
        return False
    if cand0.score_breakdown.get("author_score", 0.0) < 95.0:
        return False

    if cand0.matched_authors:
        cand_surnames, _ = extract_author_surnames(cand0.matched_authors)
        if cand_surnames and len(features.author_surnames) != len(cand_surnames):
            return False

    if features.year is None:
        return False
    if cand0.matched_year is not None and features.year != cand0.matched_year:
        return False

    etype = parsed_entry.entry_type.lower()
    pub_f = {
        k.lower(): str(v).strip()
        for k, v in cand0.raw_publisher_fields.items()
        if str(v).strip()
    }

    if status == VerificationStatus.VERIFIED_PREPRINT_ONLY:
        is_arxiv_misc = (
            etype == "misc"
            and bool(orig_f.get("eprint"))
            and orig_f.get("archiveprefix", "").lower() == "arxiv"
        )
        is_inst_techreport = etype == "techreport" and bool(orig_f.get("institution"))
        return is_arxiv_misc or is_inst_techreport

    # VERIFIED_CANONICAL venue & pagination completeness
    if cand0.venue_tier == "JOURNAL":
        if etype != "article" or not orig_f.get("journal"):
            return False
        j_clean = orig_f["journal"].replace("{", "").replace("}", "").strip()
        pub_j = pub_f.get("journal", "")
        if len(j_clean.split()) < 2 and len(pub_j.split()) >= 3:
            return False
        if "." in j_clean and "." not in pub_j:
            return False
        if "volume" in pub_f:
            if "volume" not in orig_f or orig_f["volume"] != pub_f["volume"]:
                return False
        if "number" in pub_f and "number" in orig_f:
            if normalize_pages(orig_f["number"]) != normalize_pages(pub_f["number"]):
                return False
    elif cand0.venue_tier in {"MAIN_CONF", "WORKSHOP"}:
        if etype != "inproceedings" or not orig_f.get("booktitle"):
            return False
        b_clean = orig_f["booktitle"].replace("{", "").replace("}", "").strip()
        pub_b = pub_f.get("booktitle", "")
        if len(b_clean.split()) < 3:
            return False
        if "." in b_clean and "." not in pub_b:
            return False
    elif etype == "book":
        if not orig_f.get("publisher"):
            return False

    cand_has_pages = bool(pub_f.get("pages") or pub_f.get("articleno"))
    orig_has_pages = bool(orig_f.get("pages") or orig_f.get("articleno"))
    if cand_has_pages and not orig_has_pages:
        return False
    if orig_f.get("pages") and pub_f.get("pages"):
        if not _pages_numbers_consistent(orig_f["pages"], pub_f["pages"]):
            return False

    return True


def build_initial_audit_entries(doc: ParsedBibDocument) -> list[EntryAuditResult]:
    """Construct initial UNPROCESSED EntryAuditResult objects with prebuilt search links and dedup."""
    results: list[EntryAuditResult] = []
    for ent in doc.entries:
        feat = extract_entry_features(ent)
        links = build_search_links(feat.raw_title, feat.first_author_surname)
        results.append(
            EntryAuditResult(
                cite_key=ent.cite_key,
                entry_index=ent.entry_index,
                span_start=ent.span_start,
                span_end=ent.span_end,
                original_bibtex=ent.raw_bibtex,
                original_fields=ent.fields,
                status=VerificationStatus.UNPROCESSED,
                search_links=links,
            )
        )
    return mark_duplicate_entries(results, doc.entries)


async def verify_single_entry(
    parsed_entry: ParsedBibEntry,
    client: RateLimitedHttpClient,
    cache: BibCache | None = None,
    config: AppConfig | None = None,
    *,
    force_refresh: bool = False,
    override_query_title: str | None = None,
) -> EntryAuditResult:
    """Verify a single ParsedBibEntry end-to-end (discovery -> scoring/election -> publisher BibTeX)."""
    cfg = config or client.config
    if is_template_placeholder(parsed_entry) and not override_query_title:
        return EntryAuditResult(
            cite_key=parsed_entry.cite_key,
            entry_index=parsed_entry.entry_index,
            span_start=parsed_entry.span_start,
            span_end=parsed_entry.span_end,
            original_bibtex=parsed_entry.raw_bibtex,
            original_fields=parsed_entry.fields,
            status=VerificationStatus.SUSPECTED_HALLUCINATION,
            confidence=0.0,
            warnings=[
                AuditWarning(
                    code=WarningCode.FALSE_PUBLISHED_VENUE,
                    severity="warning",
                    message="检测到 LaTeX 模板自带占位示例条目 (FirstName / Frobnication)，非真实论文",
                )
            ],
            decision="keep_original",
            search_links=build_search_links(parsed_entry.fields.get("title", "")),
        )

    features = extract_entry_features(parsed_entry)

    if override_query_title and override_query_title.strip():
        features.raw_title = override_query_title.strip()
        features.normalized_title = normalize_title(features.raw_title)
        features.title_word_count = len([w for w in features.normalized_title.split(" ") if w])

    search_links = build_search_links(features.raw_title, features.first_author_surname)
    cache_key = BibCache.build_query_key(features)

    # 1. Check SQLite cache
    if cache is not None and not force_refresh:
        cached = cache.get_query_result(cache_key, ttl_days=cfg.cache_ttl_days)
        if cached is not None:
            try:
                status = VerificationStatus(cached["status"])
                cands = [CandidateRecord.model_validate(c) for c in cached.get("candidates", [])]
                for c in cands:
                    render_candidate_variants(c, cite_key=parsed_entry.cite_key, config=cfg)
                warnings = [
                    AuditWarning.model_validate(w)
                    for w in cached.get("warnings", [])
                    if w.get("code") != WarningCode.DUPLICATE_IN_BIB.value
                ]
                _preserve_non_regressive_original_fields(parsed_entry, cands, status, cfg)
                base_decision = cached.get("decision", "keep_original")
                confidence_val = float(cached.get("confidence", 0.0))
                core_complete = _is_original_entry_core_complete(
                    parsed_entry,
                    features,
                    status,
                    confidence_val,
                    warnings,
                    cands,
                    base_decision,
                    cfg,
                )
                decision = base_decision
                if decision == "accept" and (
                    core_complete
                    or (
                        cands
                        and cands[0].canonical_bibtex.strip() == parsed_entry.raw_bibtex.strip()
                    )
                ):
                    decision = "keep_original"
                return EntryAuditResult(
                    cite_key=parsed_entry.cite_key,
                    entry_index=parsed_entry.entry_index,
                    span_start=parsed_entry.span_start,
                    span_end=parsed_entry.span_end,
                    original_bibtex=parsed_entry.raw_bibtex,
                    original_fields=parsed_entry.fields,
                    status=status,
                    confidence=confidence_val,
                    warnings=warnings,
                    selected_candidate_idx=cached.get("selected_candidate_idx"),
                    candidates=cands,
                    decision=decision,
                    is_core_complete=core_complete,
                    search_links=search_links,
                )
            except Exception:
                pass

    # 2. Staged multi-source concurrent discovery
    # Stage 2A queries fast/unlimited primary sources (Crossref + DBLP + explicit DOI/arXiv IDs).
    query_title = features.raw_title
    stage_a_tasks: dict[str, Awaitable[object]] = {}
    if query_title.strip():
        stage_a_tasks["dblp"] = search_dblp(client, query_title)
        stage_a_tasks["crossref"] = search_crossref(
            client, query_title, features.first_author_surname
        )
        if cfg.semantic_scholar_api_key.strip():
            stage_a_tasks["s2"] = search_semantic_scholar(client, query_title)

    if features.doi:
        stage_a_tasks["doi_lookup"] = lookup_crossref_doi(client, features.doi)
    if features.arxiv_id:
        stage_a_tasks["arxiv_id"] = lookup_arxiv_by_id(client, features.arxiv_id)

    discovered: list[CandidateRecord] = []
    doi_lookup_cand: CandidateRecord | None = None
    doi_is_404 = False
    arxiv_is_invalid = False
    primary_succeeded = 0
    primary_errors = 0
    succeeded_sources: set[str] = set()

    def _collect_stage_results(names: list[str], outputs: list[object]) -> None:
        nonlocal doi_lookup_cand, doi_is_404, arxiv_is_invalid, primary_succeeded, primary_errors
        for name, out in zip(names, outputs, strict=True):
            if isinstance(out, (UpstreamNetworkError, Exception)):
                if name != "s2":
                    primary_errors += 1
                continue

            if name != "s2":
                primary_succeeded += 1
                succeeded_sources.add(name)
            elif isinstance(out, list) and out:
                succeeded_sources.add("s2")

            if name == "doi_lookup" and isinstance(out, tuple):
                cand_opt, is_404 = out
                doi_lookup_cand = cand_opt
                doi_is_404 = bool(is_404)
            elif name == "arxiv_id" and isinstance(out, tuple):
                ax_list, is_bad = out
                discovered.extend(ax_list)
                arxiv_is_invalid = bool(is_bad)
            elif isinstance(out, list):
                discovered.extend(out)

    if stage_a_tasks:
        a_names = list(stage_a_tasks.keys())
        a_outputs = await asyncio.gather(*stage_a_tasks.values(), return_exceptions=True)
        _collect_stage_results(a_names, list(a_outputs))

    # Check if Stage 2A already conclusively verified a non-preprint formal entry (>= 92 score, 0 warnings)
    need_stage_b = True
    if (
        query_title.strip()
        and not features.is_preprint
        and (discovered or doi_lookup_cand is not None)
    ):
        prelim = elect_and_classify(
            features,
            [c.model_copy(deep=True) for c in discovered],
            doi_is_404=doi_is_404,
            doi_lookup_cand=(
                doi_lookup_cand.model_copy(deep=True) if doi_lookup_cand is not None else None
            ),
            arxiv_is_invalid=arxiv_is_invalid,
            all_sources_failed=False,
        )
        if (
            prelim.status == VerificationStatus.VERIFIED_CANONICAL
            and prelim.confidence >= 92.0
            and not any(w.severity in {"error", "warning"} for w in prelim.warnings)
        ):
            need_stage_b = False

    # Stage 2B queries OpenAlex & arXiv title search only when Stage 2A didn't conclusively verify
    if need_stage_b and query_title.strip():
        stage_b_tasks: dict[str, Awaitable[object]] = {
            "openalex": search_openalex(client, query_title),
        }
        if not features.arxiv_id:
            stage_b_tasks["arxiv_search"] = search_arxiv_by_title(client, query_title)
        b_names = list(stage_b_tasks.keys())
        b_outputs = await asyncio.gather(*stage_b_tasks.values(), return_exceptions=True)
        _collect_stage_results(b_names, list(b_outputs))

    # Low-priority S2 fallback when no API key is configured and primary sources found no formal record
    if (
        need_stage_b
        and not cfg.semantic_scholar_api_key.strip()
        and query_title.strip()
        and not any(c.venue_tier != "PREPRINT" for c in discovered)
        and not (primary_succeeded == 0 and primary_errors > 0)
    ):
        s2_fallback = await search_semantic_scholar(client, query_title)
        if s2_fallback:
            succeeded_sources.add("s2")
        discovered.extend(s2_fallback)

    all_sources_failed = primary_succeeded == 0 and primary_errors > 0

    # 3. Multi-dimensional scoring, guardrails, and two-branch election
    outcome = elect_and_classify(
        features,
        discovered,
        doi_is_404=doi_is_404,
        doi_lookup_cand=doi_lookup_cand,
        arxiv_is_invalid=arxiv_is_invalid,
        all_sources_failed=all_sources_failed,
        succeeded_sources=succeeded_sources,
        has_upstream_errors=(primary_errors > 0),
    )

    # 4. Route top candidate (plus optional journal extension) to publisher-native BibTeX adapters
    if outcome.candidates:
        has_j_ext = any(
            w.code == WarningCode.JOURNAL_EXTENSION_AVAILABLE for w in outcome.warnings
        )
        enrich_limit = 2 if (has_j_ext and len(outcome.candidates) >= 2) else 1
        head_enriched = await asyncio.gather(
            *(
                enrich_candidate_with_publisher_bibtex(
                    client,
                    cand,
                    cite_key=parsed_entry.cite_key,
                    cache=cache,
                    config=cfg,
                )
                for cand in outcome.candidates[:enrich_limit]
            )
        )
        tail_rendered = [
            render_candidate_variants(cand, cite_key=parsed_entry.cite_key, config=cfg)
            for cand in outcome.candidates[enrich_limit:]
        ]
        outcome.candidates = [*head_enriched, *tail_rendered]

    # 5. Persist raw upstream candidates in SQLite query_cache BEFORE per-entry original field merging
    raw_cands_for_cache = [c.model_dump() for c in outcome.candidates]

    _preserve_non_regressive_original_fields(
        parsed_entry, outcome.candidates, outcome.status, cfg
    )
    core_complete = _is_original_entry_core_complete(
        parsed_entry,
        features,
        outcome.status,
        outcome.confidence,
        outcome.warnings,
        outcome.candidates,
        outcome.decision,
        cfg,
    )

    decision = outcome.decision
    if decision == "accept" and (
        core_complete
        or (
            outcome.candidates
            and outcome.candidates[0].canonical_bibtex.strip() == parsed_entry.raw_bibtex.strip()
        )
    ):
        decision = "keep_original"

    result = EntryAuditResult(
        cite_key=parsed_entry.cite_key,
        entry_index=parsed_entry.entry_index,
        span_start=parsed_entry.span_start,
        span_end=parsed_entry.span_end,
        original_bibtex=parsed_entry.raw_bibtex,
        original_fields=parsed_entry.fields,
        status=outcome.status,
        confidence=outcome.confidence,
        warnings=outcome.warnings,
        selected_candidate_idx=outcome.selected_candidate_idx,
        candidates=outcome.candidates,
        decision=decision,
        is_core_complete=core_complete,
        search_links=search_links,
    )

    # Never cache transient network ERRORs
    if cache is not None and outcome.status != VerificationStatus.ERROR:
        cache_payload = {
            "status": result.status.value,
            "confidence": result.confidence,
            "warnings": [
                w.model_dump()
                for w in result.warnings
                if w.code != WarningCode.DUPLICATE_IN_BIB
            ],
            "selected_candidate_idx": result.selected_candidate_idx,
            "candidates": raw_cands_for_cache,
            "decision": outcome.decision,
        }
        cache.set_query_result(cache_key, cache_payload)

    return result


def merge_pasted_bibtex(
    audit_entry: EntryAuditResult,
    pasted_bibtex: str,
    config: AppConfig | None = None,
) -> EntryAuditResult:
    """Parse external pasted BibTeX, lock original cite_key, strip noise, and select as candidate[0]."""
    cfg = config or AppConfig()
    if not pasted_bibtex or "@" not in pasted_bibtex:
        raise ValueError("粘贴的内容不包含有效的 BibTeX 条目 (@type{...})")

    etype, _, raw_fields = parse_single_bibtex_block(pasted_bibtex.strip())
    cleaned = sanitize_publisher_fields(raw_fields, noise_blacklist=cfg.noise_field_blacklist)
    if not cleaned or len(cleaned) == 0:
        raise ValueError("无法从粘贴文本中提取有效的 BibTeX 字段")

    raw_title = cleaned.get("title", "")
    title = clean_display_title(raw_title) if raw_title else audit_entry.cite_key
    authors_raw = cleaned.get("author", "")
    authors = (
        [a.strip() for a in authors_raw.split(" and ") if a.strip()]
        if authors_raw
        else []
    )
    year = extract_year(cleaned)
    venue = cleaned.get("booktitle") or cleaned.get("journal") or None
    doi = extract_doi_from_text(cleaned.get("doi") or cleaned.get("url"))
    arxiv_id = extract_arxiv_id_from_text(
        cleaned.get("eprint") or cleaned.get("journal") or cleaned.get("url")
    )

    tier: VenueTier = "MAIN_CONF"
    if etype == "misc" and (arxiv_id or not venue) or is_preprint_venue(venue):
        tier = "PREPRINT"
    elif is_workshop_venue(venue):
        tier = "WORKSHOP"
    else:
        mv = match_venue_entry(venue)
        if mv:
            tier = mv.tier
        elif etype == "article":
            tier = "JOURNAL"

    manual_cand = CandidateRecord(
        source_discovery="manual",
        bibtex_origin="Manual Paste",
        venue_tier=tier,
        canonical_venue_id=get_canonical_venue_id(venue) if tier != "PREPRINT" else None,
        score=100.0,
        score_breakdown={"title_score": 100.0, "author_score": 100.0, "year_score": 100.0},
        matched_title=title,
        matched_authors=authors,
        matched_year=year,
        matched_venue=venue,
        doi=doi,
        arxiv_id=arxiv_id,
        url=cleaned.get("url") or (f"https://doi.org/{doi}" if doi else None),
        entry_type=etype,
        raw_publisher_fields=cleaned,
    )
    render_candidate_variants(manual_cand, cite_key=audit_entry.cite_key, config=cfg)

    # Remove previous Manual Paste entries if user pastes again, then insert at index 0
    remaining = [c for c in audit_entry.candidates if c.bibtex_origin != "Manual Paste"]
    audit_entry.candidates = [manual_cand, *remaining][:5]
    audit_entry.selected_candidate_idx = 0
    audit_entry.decision = "accept"
    audit_entry.custom_bibtex = None
    audit_entry.confidence = 100.0
    audit_entry.status = (
        VerificationStatus.VERIFIED_PREPRINT_ONLY
        if tier == "PREPRINT"
        else VerificationStatus.VERIFIED_CANONICAL
    )
    # Keep only duplicate warnings if present; clear prior mismatch/hallucination warnings
    audit_entry.warnings = [
        w for w in audit_entry.warnings if w.code == WarningCode.DUPLICATE_IN_BIB
    ]
    return audit_entry


async def run_verification_pipeline(
    doc: ParsedBibDocument,
    config: AppConfig | None = None,
    cache: BibCache | None = None,
    *,
    force_refresh: bool = False,
    on_entry_updated: ProgressCallback | None = None,
    cancel_event: asyncio.Event | None = None,
    client: RateLimitedHttpClient | None = None,
    max_parallel_entries: int = 5,
) -> list[EntryAuditResult]:
    """Run full concurrent verification pipeline on a ParsedBibDocument with SSE callback support."""
    cfg = config or AppConfig()
    results = build_initial_audit_entries(doc)
    total = len(doc.entries)
    if total == 0:
        return results

    owns_client = client is None
    http_client = client or RateLimitedHttpClient(config=cfg)
    entry_sem = asyncio.Semaphore(max_parallel_entries)
    completed = 0
    progress_lock = asyncio.Lock()

    async def _worker(idx: int, pe: ParsedBibEntry) -> None:
        nonlocal completed
        if cancel_event is not None and cancel_event.is_set():
            return
        async with entry_sem:
            if cancel_event is not None and cancel_event.is_set():
                return
            verified = await verify_single_entry(
                pe,
                http_client,
                cache=cache,
                config=cfg,
                force_refresh=force_refresh,
            )
            async with progress_lock:
                results[idx] = verified
                completed += 1
                curr_completed = completed
                if on_entry_updated is not None:
                    cb_res = on_entry_updated(verified, curr_completed, total)
                    if inspect.isawaitable(cb_res):
                        await cb_res

    try:
        await asyncio.gather(*(_worker(i, pe) for i, pe in enumerate(doc.entries)))
    finally:
        if owns_client:
            await http_client.aclose()

    mark_duplicate_entries(results, doc.entries)
    return results
