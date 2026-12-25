"""Regression tests for real-world patterns discovered from user's curated examples/*.bib."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from bibcanon.adapters.openreview import fetch_openreview_or_neurips_bibtex
from bibcanon.core.bib_parser import parse_bib_content, parse_bib_file, splice_bib_document
from bibcanon.core.formatter import apply_title_case_protection
from bibcanon.core.normalizer import extract_entry_features, is_template_placeholder
from bibcanon.core.pipeline import build_initial_audit_entries, verify_single_entry
from bibcanon.core.scorer import elect_and_classify, refine_candidate_tier
from bibcanon.core.venue_dict import get_canonical_venue_id, is_preprint_venue
from bibcanon.models import CandidateRecord, VerificationStatus, WarningCode
from bibcanon.providers.arxiv import fetch_arxiv_official_bibtex, lookup_arxiv_by_id
from bibcanon.providers.base import RateLimitedHttpClient, UpstreamNetworkError
from bibcanon.providers.crossref import parse_crossref_item
from bibcanon.providers.dblp import search_dblp


def test_ieee_and_acm_dois_never_produce_false_arxiv_ids_or_false_duplicates() -> None:
    bib = """
@INPROCEEDINGS{guan2024hallusionbench,
  author={Guan, Tianrui and Liu, Fuxiao},
  booktitle={2024 IEEE/CVF Conference on Computer Vision and Pattern Recognition (CVPR)},
  title={{HallusionBench}: An Advanced Diagnostic Suite},
  year={2024},
  doi={10.1109/CVPR52733.2024.01363}
}

@INPROCEEDINGS{li2024seedbench,
  author={Li, Bohao and Ge, Yuying},
  booktitle={2024 IEEE/CVF Conference on Computer Vision and Pattern Recognition (CVPR)},
  title={{SEED-Bench}: Benchmarking Multimodal Large Language Models},
  year={2024},
  doi={10.1109/CVPR52733.2024.01263}
}

@INPROCEEDINGS{acuna2018polygonrnnpp,
  author={Acuna, David and Fidler, Sanja},
  booktitle={2018 IEEE/CVF Conference on Computer Vision and Pattern Recognition},
  title={Efficient Interactive Annotation of Segmentation Datasets},
  year={2018},
  doi={10.1109/CVPR.2018.00096}
}

@article{sangkloy2016sketchy,
  author={Sangkloy, Patsorn and Hays, James},
  title={The {Sketchy} database},
  journal={ACM Trans. Graph.},
  year={2016},
  doi={10.1145/2897824.2925954}
}
"""
    doc = parse_bib_content(bib)
    for ent in doc.entries:
        feat = extract_entry_features(ent)
        assert feat.arxiv_id is None, f"Unexpected false arxiv_id={feat.arxiv_id} on {ent.cite_key}"
        assert feat.doi is not None

    audits = build_initial_audit_entries(doc)
    for a in audits:
        assert not any(w.code == WarningCode.DUPLICATE_IN_BIB for w in a.warnings)


def test_acl_braced_venues_and_expanded_venue_dictionary() -> None:
    assert (
        get_canonical_venue_id(
            "Proceedings of the 60th Annual Meeting of the {A}ssociation for {C}omputational {L}inguistics (Volume 1: Long Papers)"
        )
        == "ACL"
    )
    assert (
        get_canonical_venue_id(
            "Proceedings of the 2025 Conference of the Nations of the {A}mericas Chapter of the {A}ssociation for {C}omputational {L}inguistics"
        )
        == "NAACL"
    )
    assert get_canonical_venue_id("First Conference on Language Modeling") == "COLM"
    assert get_canonical_venue_id("Document Analysis and Recognition -- ICDAR 2024") == "ICDAR"
    assert get_canonical_venue_id("IEEE Robotics and Automation Letters") == "RA-L"
    assert (
        get_canonical_venue_id("Proc. ACM Interact. Mob. Wearable Ubiquitous Technol.")
        == "IMWUT"
    )


def test_partial_intra_word_braces_in_titles_preserved_intact() -> None:
    cases = [
        "{{P}oly{G}en: An Autoregressive Generative Model of 3{D} Meshes}",
        "{P}oly{G}en: An Autoregressive Generative Model of 3{D} Meshes",
        "Lo{RA}: Low-Rank Adaptation of Large Language Models",
        "Mini{CPM}: Unveiling the Potential of Small Language Models",
        "Modelling trajectories by using {B}{\\'e}zier curves",
        "DeepLab{V3} for Semantic Segmentation",
    ]
    for raw in cases:
        out = apply_title_case_protection(raw)
        assert "{{" not in out or raw.startswith("{{")
        # Re-applying must be strictly idempotent
        assert apply_title_case_protection(out) == out
    assert apply_title_case_protection("DeepLab{V3} for Semantic Segmentation") == "DeepLab{V3} for Semantic Segmentation"


@pytest.mark.asyncio
async def test_neurips_direct_pdf_url_fetches_bib_without_downloading_pdf() -> None:
    pdf_url = "https://proceedings.neurips.cc/paper_files/paper/2023/file/6dcf277ea32ce3288914faf369fe6de0-Paper-Conference.pdf"
    expected_bib_url = "https://proceedings.neurips.cc/paper_files/paper/2023/file/6dcf277ea32ce3288914faf369fe6de0-Bibtex-Conference.bib"
    nips_bib = """@inproceedings{liu2023llava,
      author = {Liu, Haotian and Li, Chunyuan},
      booktitle = {Advances in Neural Information Processing Systems},
      pages = {34892--34916},
      title = {Visual Instruction Tuning},
      volume = {36},
      year = {2023}
    }"""

    with respx.mock(assert_all_called=True) as router:
        # Notice we do NOT mock the .pdf URL: if code tried to download .pdf, respx would fail!
        router.get(expected_bib_url).mock(return_value=httpx.Response(200, text=nips_bib))
        async with RateLimitedHttpClient(enable_rate_sleep=False, backoff_base=0.0) as client:
            res = await fetch_openreview_or_neurips_bibtex(
                client,
                CandidateRecord(
                    source_discovery="dblp",
                    venue_tier="MAIN_CONF",
                    canonical_venue_id="NeurIPS",
                    matched_title="Visual Instruction Tuning",
                    matched_year=2023,
                    ee_urls=[pdf_url],
                ),
            )
    assert res is not None
    assert res[0] == "NeurIPS Proceedings"
    assert res[2]["pages"] == "34892--34916"


@pytest.mark.asyncio
async def test_template_placeholder_short_circuits_with_zero_network_calls() -> None:
    bib = """@article{Alpher02,
      author = {FirstName Alpher},
      title = {Frobnication},
      journal = {IEEE TPAMI},
      year = 2002
    }"""
    ent = parse_bib_content(bib).entries[0]
    assert is_template_placeholder(ent) is True

    with respx.mock(assert_all_called=True):
        async with RateLimitedHttpClient(enable_rate_sleep=False, backoff_base=0.0) as client:
            res = await verify_single_entry(ent, client)
    assert res.status == VerificationStatus.SUSPECTED_HALLUCINATION
    assert any("模板自带占位" in w.message for w in res.warnings)


def test_unlisted_venue_abbreviation_and_corporate_team_author_matching() -> None:
    # 1. Unlisted IEEE journal ("IEEE Sensors Journal" vs DBLP "IEEE Sens. J.") -> VERIFIED_CANONICAL
    bib_sens = """@article{Wang_2024_Recognition,
      author={Wang, Yifeng and Zhao, Yi},
      journal={IEEE Sensors Journal},
      title={Wearable Sensor Handwriting Recognition},
      year={2024}
    }"""
    feat_sens = extract_entry_features(parse_bib_content(bib_sens).entries[0])
    cand_sens = CandidateRecord(
        source_discovery="dblp",
        venue_tier="JOURNAL",
        matched_title="Wearable Sensor Handwriting Recognition",
        matched_authors=["Yifeng Wang", "Yi Zhao"],
        matched_year=2024,
        matched_venue="IEEE Sens. J.",
        doi="10.1109/JSEN.2024.12345",
    )
    out_sens = elect_and_classify(feat_sens, [cand_sens])
    assert out_sens.status == VerificationStatus.VERIFIED_CANONICAL
    assert not any(w.code == WarningCode.VENUE_DIFFERS_FROM_ORIGINAL for w in out_sens.warnings)

    # 2. Corporate Team author (`Team, Chameleon` on exact arXiv ID `2405.09818`)
    bib_team = """@article{chameleon2024,
      title={Chameleon: Mixed-modal early-fusion foundation models},
      author={Team, Chameleon},
      journal={arXiv preprint arXiv:2405.09818},
      year={2024}
    }"""
    feat_team = extract_entry_features(parse_bib_content(bib_team).entries[0])
    cand_team = CandidateRecord(
        source_discovery="arxiv",
        venue_tier="PREPRINT",
        matched_title="Chameleon: Mixed-Modal Early-Fusion Foundation Models",
        matched_authors=["Armen Aghajanyan", "Lili Yu"],
        matched_year=2024,
        matched_venue="arXiv:2405.09818",
        arxiv_id="2405.09818",
    )
    out_team = elect_and_classify(feat_team, [cand_team])
    assert out_team.status == VerificationStatus.VERIFIED_PREPRINT_ONLY
    assert not any(w.code == WarningCode.AUTHOR_MISMATCH for w in out_team.warnings)


def test_lossless_roundtrip_on_all_user_example_bib_files() -> None:
    examples_dir = Path(__file__).resolve().parent.parent / "examples"
    if not examples_dir.exists():
        pytest.skip("examples directory not present")

    bib_files = list(examples_dir.glob("*.bib"))
    assert len(bib_files) >= 3
    for bf in bib_files:
        doc = parse_bib_file(bf)
        assert len(doc.entries) >= 50
        audits = build_initial_audit_entries(doc)
        spliced, stats = splice_bib_document(doc.raw_text, audits)
        # When all entries are keep_original, spliced output is 100% byte-identical!
        assert spliced == doc.raw_text
        assert stats.kept_original_count == len(doc.entries)


def test_springer_lncs_multi_container_and_repository_preprint_tiers() -> None:
    # 1. ECCV Springer LNCS chapter with ['Lecture Notes in Computer Science', 'Computer Vision – ECCV 2020']
    eccv_cr = parse_crossref_item(
        {
            "title": ["BézierSketch: A Generative Model for Scalable Vector Sketches"],
            "author": [{"given": "Ayan", "family": "Das"}, {"given": "Yi-Zhe", "family": "Song"}],
            "container-title": ["Lecture Notes in Computer Science", "Computer Vision – ECCV 2020"],
            "published-print": {"date-parts": [[2020]]},
            "DOI": "10.1007/978-3-030-58574-7_38",
            "type": "book-chapter",
            "page": "632-647",
        }
    )
    assert eccv_cr is not None
    assert eccv_cr.venue_tier == "MAIN_CONF"
    assert eccv_cr.canonical_venue_id == "ECCV"
    assert eccv_cr.matched_venue == "Computer Vision – ECCV 2020"

    bib_eccv = """@inproceedings{das2020beziersketch,
      author = {Das, Ayan and Song, Yi-Zhe},
      title = {{B\\'{e}zierSketch}: A Generative Model for Scalable Vector Sketches},
      booktitle = {Proceedings of the 16th European Conference on Computer Vision (ECCV), Part XXVI},
      pages = {632--647},
      year = {2020}
    }"""
    out_eccv = elect_and_classify(
        extract_entry_features(parse_bib_content(bib_eccv).entries[0]), [eccv_cr]
    )
    assert out_eccv.status == VerificationStatus.VERIFIED_CANONICAL
    assert not out_eccv.warnings

    # 2. ACPR Springer LNCS chapter titled "Pattern Recognition" must NOT become PR journal!
    acpr_cr = parse_crossref_item(
        {
            "title": ["CASIA-onDo: A New Database for Online Handwritten Document Analysis"],
            "author": [{"given": "Yu-Ting", "family": "Yang"}, {"given": "Cheng-Lin", "family": "Liu"}],
            "container-title": ["Lecture Notes in Computer Science", "Pattern Recognition"],
            "published-print": {"date-parts": [[2022]]},
            "DOI": "10.1007/978-3-031-02444-3_13",
            "type": "book-chapter",
        }
    )
    assert acpr_cr is not None
    assert acpr_cr.venue_tier == "MAIN_CONF"
    assert acpr_cr.canonical_venue_id is None
    bib_acpr = """@inproceedings{yang2022casiaondo,
      author = {Yang, Yu-Ting and Liu, Cheng-Lin},
      title = {{CASIA-onDo}: A New Database for Online Handwritten Document Analysis},
      booktitle = {Proceedings of the 6th Asian Conference on Pattern Recognition (ACPR 2021), Revised Selected Papers, Part II},
      pages = {174--188},
      year = {2022}
    }"""
    out_acpr = elect_and_classify(
        extract_entry_features(parse_bib_content(bib_acpr).entries[0]), [acpr_cr]
    )
    assert out_acpr.status == VerificationStatus.VERIFIED_CANONICAL
    assert not out_acpr.warnings

    # 3. PsyArXiv & Zenodo must be strictly PREPRINT, never MAIN_CONF
    assert is_preprint_venue("PsyArXiv (OSF Preprints)")
    assert is_preprint_venue("Zenodo (CERN)")
    zenodo_cand = refine_candidate_tier(
        CandidateRecord(
            source_discovery="openalex",
            venue_tier="MAIN_CONF",
            matched_title="Dataset Deposit",
            matched_venue="Zenodo",
            doi="10.5281/zenodo.18299326",
        )
    )
    assert zenodo_cand.venue_tier == "PREPRINT"

    # 4. Crossref split `title` + `subtitle` (common on ACM TOG / DAS records)
    sketchy_cr = parse_crossref_item(
        {
            "title": ["The sketchy database"],
            "subtitle": ["learning to retrieve badly drawn bunnies"],
            "author": [{"given": "Patsorn", "family": "Sangkloy"}, {"given": "James", "family": "Hays"}],
            "container-title": ["ACM Transactions on Graphics"],
            "published-print": {"date-parts": [[2016]]},
            "DOI": "10.1145/2897824.2925954",
            "type": "journal-article",
        }
    )
    assert sketchy_cr is not None
    assert (
        sketchy_cr.matched_title
        == "The sketchy database: learning to retrieve badly drawn bunnies"
    )

    # 5. Short-title (<= 4 words) must NOT falsely trigger Rule A AUTHOR_MISMATCH on superset title
    # AND partial upstream failure (DBLP + OpenAlex down on @techreport) must map to ERROR, not hallucination
    bib_mdn = """@techreport{bishop1994mdn,
      author = {Bishop, Christopher M.},
      title = {Mixture Density Networks},
      institution = {Aston University},
      number = {NCRG/94/004},
      year = {1994}
    }"""
    unrelated_graph_mdn = CandidateRecord(
        source_discovery="arxiv",
        venue_tier="PREPRINT",
        matched_title="Graph Mixture Density Networks",
        matched_authors=["Federico Errica", "Davide Bacciu"],
        matched_year=2020,
        arxiv_id="2012.03085",
    )
    out_mdn_outage = elect_and_classify(
        extract_entry_features(parse_bib_content(bib_mdn).entries[0]),
        [unrelated_graph_mdn],
        succeeded_sources={"crossref", "arxiv_search"},
        has_upstream_errors=True,
    )
    assert out_mdn_outage.status == VerificationStatus.ERROR
    assert not any(w.code == WarningCode.AUTHOR_MISMATCH for w in out_mdn_outage.warnings)

    # 6. Identical-title 1-page Erratum (vol 73, p. 95-95) must lose tiebreak to real paper (vol 72, p. 295-307)
    bib_plam = """@article{plamondon1995kinematic,
      author  = {Plamondon, R\\'{e}jean},
      title   = {A Kinematic Theory of Rapid Human Movements. {Part I}. Movement Representation and Generation},
      journal = {Biological Cybernetics},
      volume  = {72},
      number  = {4},
      pages   = {295--307},
      year    = {1995}
    }"""
    erratum_cand = CandidateRecord(
        source_discovery="crossref",
        venue_tier="JOURNAL",
        matched_title="A kinematic theory of rapid human movements: Part I. Movement representation and generation",
        matched_authors=["Réjean Plamondon"],
        matched_year=1995,
        matched_venue="Biological Cybernetics",
        doi="10.1007/bf00199059",
        crossref_extra={"volume": "73", "issue": "1", "page": "95-95"},
    )
    article_cand = CandidateRecord(
        source_discovery="crossref",
        venue_tier="JOURNAL",
        matched_title="A kinematic theory of rapid human movements: Part I. Movement representation and generation",
        matched_authors=["Réjean Plamondon"],
        matched_year=1995,
        matched_venue="Biological Cybernetics",
        doi="10.1007/bf00202785",
        crossref_extra={"volume": "72", "issue": "4", "page": "295-307"},
    )
    out_plam = elect_and_classify(
        extract_entry_features(parse_bib_content(bib_plam).entries[0]),
        [erratum_cand, article_cand],
    )
    assert out_plam.candidates[0].doi == "10.1007/bf00202785"


def test_unicode_and_latex_accent_title_protection_and_techreport() -> None:
    # Unicode accented CamelCase word must wrap whole word, never split at 'é'
    assert (
        apply_title_case_protection("BézierSketch: A Generative Model")
        == "{BézierSketch}: A Generative Model"
    )
    # Mid-word unbraced LaTeX accent must NEVER corrupt \'e into \'{ezierSketch}
    assert (
        apply_title_case_protection(r"B\'ezierSketch: A generative model")
        == r"B\'ezierSketch: A generative model"
    )
    assert (
        apply_title_case_protection(r"{B\'{e}zierSketch}: A Generative Model")
        == r"{B\'{e}zierSketch}: A Generative Model"
    )

    # Institutional @techreport without journal upgrade stays VERIFIED_CANONICAL & keep_original
    bib_tr = """@techreport{bishop1994mdn,
      author = {Bishop, Christopher M.},
      title = {Mixture Density Networks},
      institution = {Aston University},
      number = {NCRG/94/004},
      year = {1994}
    }"""
    oa_repo = CandidateRecord(
        source_discovery="openalex",
        venue_tier="PREPRINT",
        matched_title="Mixture density networks",
        matched_authors=["Chris Bishop"],
        matched_year=1994,
        matched_venue="Aston Publications Explorer",
    )
    out_tr = elect_and_classify(
        extract_entry_features(parse_bib_content(bib_tr).entries[0]), [oa_repo]
    )
    assert out_tr.status == VerificationStatus.VERIFIED_CANONICAL
    assert out_tr.decision == "keep_original"


@pytest.mark.asyncio
async def test_arxiv_comment_venue_v1_year_dblp_non200_and_core_complete() -> None:
    gat_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
      <entry>
        <id>http://arxiv.org/abs/1710.10903v3</id>
        <published>2017-10-30T00:00:00Z</published>
        <title>Graph Attention Networks</title>
        <author><name>Petar Veličković</name></author>
        <author><name>Yoshua Bengio</name></author>
        <arxiv:comment>To appear at ICLR 2018. 12 pages, 2 figures</arxiv:comment>
        <arxiv:primary_category term="stat.ML"/>
      </entry>
    </feed>"""

    vae_drifted_bib = """@misc{kingma2022autoencoding,
      title={Auto-Encoding Variational Bayes},
      author={Diederik P Kingma and Max Welling},
      year={2022},
      eprint={1312.6114},
      archivePrefix={arXiv},
      primaryClass={stat.ML}
    }"""

    acm_bib = """@article{eitz2012,
      author = {Eitz, Mathias and Hays, James and Alexa, Marc},
      title = {How do humans sketch objects?},
      journal = {ACM Transactions on Graphics},
      volume = {31},
      number = {4},
      pages = {1–10},
      year = {2012},
      doi = {10.1145/2185520.2185540}
    }"""

    with respx.mock(assert_all_called=False) as router:
        router.get("https://export.arxiv.org/api/query").mock(
            return_value=httpx.Response(200, text=gat_xml)
        )
        router.get("https://arxiv.org/bibtex/1312.6114").mock(
            return_value=httpx.Response(200, text=vae_drifted_bib)
        )
        # Simulate cloud datacenter HTTP 202 HTML bot-check from DBLP -> must raise UpstreamNetworkError
        router.get("https://dblp.org/search/publ/api").mock(
            return_value=httpx.Response(202, text="<html>Making sure you're not a bot</html>")
        )
        router.get("https://api.crossref.org/works").mock(
            return_value=httpx.Response(
                200,
                json={
                    "message": {
                        "items": [
                            {
                                "title": ["How do humans sketch objects?"],
                                "author": [
                                    {"given": "Mathias", "family": "Eitz"},
                                    {"given": "James", "family": "Hays"},
                                    {"given": "Marc", "family": "Alexa"},
                                ],
                                "container-title": ["ACM Transactions on Graphics"],
                                "published-print": {"date-parts": [[2012]]},
                                "DOI": "10.1145/2185520.2185540",
                                "type": "journal-article",
                                "volume": "31",
                                "issue": "4",
                                "page": "1-10",
                            }
                        ]
                    }
                },
            )
        )
        router.get("https://api.openalex.org/works").mock(
            return_value=httpx.Response(200, json={"results": []})
        )
        router.get("https://api.semanticscholar.org/graph/v1/paper/search").mock(
            return_value=httpx.Response(429)
        )
        router.get("https://doi.org/10.1145/2185520.2185540").mock(
            return_value=httpx.Response(200, text=acm_bib)
        )

        async with RateLimitedHttpClient(enable_rate_sleep=False, backoff_base=0.0) as client:
            # 1. arXiv <comment> extracts ICLR 2018 formal candidate
            cands_gat, bad = await lookup_arxiv_by_id(client, "1710.10903")
            assert not bad
            assert any(
                c.canonical_venue_id == "ICLR" and c.matched_year == 2018 for c in cands_gat
            )

            # 2. arXiv v1 initial release year (2013) preserved over v11 revision year (2022)
            ax_res = await fetch_arxiv_official_bibtex(
                client, "1312.6114", fallback_fields={"title": "VAE", "year": "2013"}
            )
            assert ax_res is not None and ax_res[1]["year"] == "2013"

            # 3. DBLP 202 raises UpstreamNetworkError instead of pretending 0 hits exist
            with pytest.raises(UpstreamNetworkError):
                await search_dblp(client, "Graph Attention Networks")

            # 4. Already complete ACM TOG entry keeps `44:1--44:10` and sets is_core_complete=True, decision="keep_original"
            clean_tog_bib = """@article{eitz2012humans,
              author  = {Eitz, Mathias and Hays, James and Alexa, Marc},
              title   = {How Do Humans Sketch Objects?},
              journal = {ACM Transactions on Graphics},
              volume  = {31},
              number  = {4},
              pages   = {44:1--44:10},
              year    = {2012}
            }"""
            res_clean = await verify_single_entry(
                parse_bib_content(clean_tog_bib).entries[0], client
            )
            assert res_clean.status == VerificationStatus.VERIFIED_CANONICAL
            assert res_clean.is_core_complete is True
            assert res_clean.decision == "keep_original"
            assert "pages = {44:1--44:10}" in res_clean.candidates[0].canonical_bibtex

            # 5. Incomplete ACM TOG entry (missing volume/pages) gets is_core_complete=False, decision="accept"
            incomplete_tog_bib = """@article{eitz2012incomplete,
              author  = {Eitz, Mathias and Hays, James and Alexa, Marc},
              title   = {How Do Humans Sketch Objects?},
              journal = {ACM Transactions on Graphics},
              year    = {2012}
            }"""
            res_inc = await verify_single_entry(
                parse_bib_content(incomplete_tog_bib).entries[0], client
            )
            assert res_inc.status == VerificationStatus.VERIFIED_CANONICAL
            assert res_inc.is_core_complete is False
            assert res_inc.decision == "accept"
