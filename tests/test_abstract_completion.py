import json
from pathlib import Path
import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup

from papersentry.abstract_candidates import (
    choose_best_candidate,
    evaluate_candidate,
    title_similarity,
)
from papersentry.abstract_resolver import resolve_abstract
from papersentry.abstract_workflow import _apply_resolution
from papersentry.models import Article
from papersentry.parser import _extract_summary, clean_abstract_text


FIXTURES = json.loads(
    (Path(__file__).parent / "fixtures" / "abstract_sources.json").read_text(encoding="utf-8")
)


class AbstractCompletionRegressionTests(unittest.TestCase):
    def test_rsc_structural_boundaries_remove_only_templates(self):
        result = _extract_summary(FIXTURES["rsc"])
        self.assertEqual(result["abstract_quality"], "complete")
        self.assertEqual(result["abstract_source"], "rss:rsc_structured")
        self.assertTrue(result["summary"].startswith("A multifunctional zwitterionic"))
        self.assertIn("26.69% certified efficiency", result["summary"])
        self.assertNotIn("To cite this article", result["summary"])
        self.assertNotIn("Royal Society of Chemistry", result["summary"])
        self.assertNotIn("Wanli Li", result["summary"])

    def test_aps_tail_is_removed_but_ellipsis_remains_truncated(self):
        result = _extract_summary(FIXTURES["aps"])
        self.assertEqual(result["summary"], "")
        self.assertEqual(result["abstract_quality"], "truncated")
        self.assertTrue(result["rss_summary"].endswith("…"))
        self.assertNotIn("Phys. Rev.", result["rss_summary"])

    def test_pnas_significance_teaser_is_not_complete(self):
        result = _extract_summary(FIXTURES["pnas"])
        self.assertEqual(result["summary"], "")
        self.assertEqual(result["abstract_quality"], "truncated")

    def test_wiley_uses_only_text_after_explicit_abstract_heading(self):
        result = _extract_summary(FIXTURES["wiley"])
        self.assertEqual(result["abstract_quality"], "complete")
        self.assertEqual(result["abstract_source"], "rss:wiley_abstract")
        self.assertTrue(result["summary"].startswith("Although pyroelectric"))
        self.assertNotIn("short TOC teaser", result["summary"])

    def test_nature_generic_blurb_is_preview_not_abstract(self):
        result = _extract_summary(FIXTURES["nature"])
        self.assertEqual(result["summary"], "")
        self.assertEqual(result["abstract_quality"], "short")
        self.assertIn("Dense covalent networks", result["rss_summary"])

    def test_sciencedirect_metadata_does_not_become_summary(self):
        result = _extract_summary(FIXTURES["sciencedirect"])
        self.assertEqual(result["summary"], "")
        self.assertEqual(result["rss_summary"], "")
        self.assertEqual(result["abstract_quality"], "metadata")

    def test_crossref_jats_preserves_scientific_notation(self):
        text = BeautifulSoup(FIXTURES["crossref_jats"]["abstract"], "html.parser").get_text(" ", strip=True)
        cleaned = clean_abstract_text(text)
        for token in ("β-sheet", "π–π", "156.2 MJ m−3", "25 °C", "FeCl4−", "PEDOT:PSS"):
            self.assertIn(token, cleaned)

    def test_source_boundaries_beat_a_long_generic_description(self):
        bounded = evaluate_candidate(
            "We report a controlled polymer synthesis. The resulting network doubles toughness and retains full recovery after cycling.",
            "article_meta:citation_abstract",
            title="Controlled polymer networks",
            boundary="explicit",
            confidence=0.95,
        )
        generic = evaluate_candidate(
            "This publisher landing page describes related research. " * 30,
            "article_meta:description",
            title="Controlled polymer networks",
            boundary="generic",
            confidence=0.6,
        )
        best, _preview = choose_best_candidate([generic, bounded])
        self.assertIs(best, bounded)

    def test_crossref_title_search_requires_strong_match(self):
        target = "Grid-like microphase separation of hydrogels for flexible electronics"
        wrong = "Catalytic conversion of methane over zeolite-supported nickel"
        candidate = evaluate_candidate(
            "This unrelated study reports a complete scientific result. It contains multiple sentences and enough text to pass a naive length-only validator.",
            "crossref_title_search",
            title=target,
            matched_title=wrong,
            boundary="explicit",
        )
        self.assertLess(title_similarity(target, wrong), 0.86)
        self.assertNotEqual(candidate.quality, "complete")
        self.assertIn("below 0.860", candidate.error)

    def test_resolver_collects_all_layers_before_selecting(self):
        rss_text = (
            "This generic description introduces a polymer study and its broad context. "
            "It describes several related materials and repeats landing-page information. "
            "The text is deliberately long enough to pass a naive completeness rule, but "
            "its boundary is generic rather than an explicit abstract. " * 3
        )
        citation = (
            "We synthesize a controlled polyurethane network using reversible ionic junctions. "
            "The resulting elastomer reaches 180 MJ m−3 toughness and recovers after 1,000 cycles."
        )
        page = {
            "status_code": 200,
            "final_url": "https://example.test/article",
            "html": f'<meta name="citation_abstract" content="{citation}">',
            "error": "",
        }
        empty_crossref = evaluate_candidate(
            "",
            "crossref",
            title="Controlled polyurethane networks",
            error="fixture: no Crossref abstract",
        )
        with patch("papersentry.abstract_resolver._fetch_page", return_value=page), patch(
            "papersentry.abstract_resolver._crossref_doi_candidate",
            return_value=empty_crossref,
        ):
            result = resolve_abstract(
                "https://example.test/article",
                rss_data={"summary": rss_text},
                title="Controlled polyurethane networks",
                doi="10.1000/example",
                include_external=False,
            )
        self.assertEqual(result["abstract_source"], "article_meta:citation_abstract")
        self.assertEqual(result["abstract"], citation)
        self.assertGreaterEqual(len(result["candidates"]), 3)
        self.assertIn("rss:summary", {item["source"] for item in result["candidates"]})

    def test_lower_rank_candidate_does_not_overwrite_trusted_abstract(self):
        article = Article(
            title="Trusted abstract",
            summary=(
                "We report a trusted publisher abstract with complete methods. "
                "The measured response remains stable after repeated cycling."
            ),
            summary_zh="可信翻译",
            abstract_source="article_meta:citation_abstract",
            abstract_quality="complete",
        )
        result = {
            "abstract": (
                "We report a lower-ranked RSS abstract with complete methods. "
                "The measured response remains stable after repeated cycling."
            ),
            "abstract_raw": "lower ranked",
            "abstract_source": "rss:structured",
            "abstract_error": "",
            "rss_summary": "",
            "doi_found": "",
        }
        action, changed = _apply_resolution(article, result, force=False)
        self.assertEqual(action, "unchanged")
        self.assertFalse(changed)
        self.assertEqual(article.summary_zh, "可信翻译")
        self.assertIn("trusted publisher", article.summary)

    def test_latex_style_wrapper_is_removed_but_content_is_preserved(self):
        from papersentry.parser import clean_abstract_text

        text = r"The result appears in Phys. Rev. Lett. \textbf{131}, 060602."
        self.assertEqual(
            clean_abstract_text(text),
            "The result appears in Phys. Rev. Lett. 131, 060602.",
        )
    def test_math_latex_commands_are_preserved(self):
        from papersentry.parser import clean_abstract_text

        text = r"The cathode supports ${\mathrm{FeCl}}_4^{-}$ transport."
        self.assertEqual(clean_abstract_text(text), text)

    def test_inline_abstract_label_is_removed_case_insensitively(self):
        from papersentry.parser import clean_abstract_text

        expected = "We report a complete study. Measurements confirm the result."
        for label in ("ABSTRACT", "Abstract", "abstract"):
            with self.subTest(label=label):
                self.assertEqual(clean_abstract_text(f"{label} {expected}"), expected)
    def test_acs_navigation_prefix_is_removed_without_touching_body(self):
        from papersentry.parser import clean_abstract_text

        body = (
            "We report a controlled polymer synthesis with complete conversion. "
            "Mechanical testing confirms stable recovery after repeated cycling."
        )
        cleaned = clean_abstract_text(
            "High Resolution Image Download MS PowerPoint Slide " + body
        )
        self.assertEqual(cleaned, body)
    def test_changed_english_clears_stale_translation(self):
        article = Article(
            title="Completion target",
            summary="This short landing-page description is not a complete scientific abstract.",
            summary_zh="旧翻译",
            abstract_source="content",
            abstract_quality="complete",
        )
        result = {
            "abstract": (
                "We report a complete publisher-bounded abstract for the target material. "
                "Controlled tests demonstrate improved strength and recovery after cycling."
            ),
            "abstract_raw": "publisher raw",
            "abstract_source": "publisher_selector:wiley:.abstract",
            "abstract_error": "",
            "rss_summary": "",
            "doi_found": "",
        }
        action, changed = _apply_resolution(article, result, force=False)
        self.assertTrue(changed)
        self.assertIn(action, {"filled", "replaced"})
        self.assertEqual(article.summary_zh, "")
        self.assertEqual(article.abstract_quality, "complete")
    def test_nature_author_and_source_data_blocks_are_rejected(self):
        for text in (
            "Author notes These authors contributed equally. Authors and Affiliations "
            "Department of Chemistry, Example University. View author publications.",
            "Source Data Fig. 1 Raw data for plotting Fig. 1. Source Data Fig. 2 "
            "Raw data for plotting Fig. 2. Source Data Fig. 3 contains measurements.",
        ):
            candidate = evaluate_candidate(
                text,
                "publisher_selector:nature:section",
                title="A scientific article",
                boundary="explicit",
                confidence=0.98,
            )
            self.assertNotEqual(candidate.quality, "complete")
    def test_page_identity_mismatch_rejects_other_article(self):
        page = {
            "status_code": 200,
            "final_url": "https://example.test/wrong",
            "html": (
                '<meta name="citation_title" content="An unrelated catalyst paper">'
                '<meta name="citation_doi" content="10.1000/wrong">'
                '<meta name="citation_abstract" content="'
                'This is a complete but unrelated abstract with detailed methods. '
                'Its results cannot be assigned to the requested target article.">'
            ),
            "error": "",
        }
        empty_crossref = evaluate_candidate(
            "",
            "crossref",
            title="Target polymer paper",
            error="fixture: no Crossref abstract",
        )
        with patch("papersentry.abstract_resolver._fetch_page", return_value=page), patch(
            "papersentry.abstract_resolver._crossref_doi_candidate",
            return_value=empty_crossref,
        ):
            result = resolve_abstract(
                "https://example.test/target",
                rss_data={},
                title="Target polymer paper",
                doi="10.1000/target",
                include_external=False,
            )
        self.assertEqual(result["abstract"], "")
        self.assertIn("page DOI mismatch", result["abstract_error"])

    def test_wiley_toc_cover_wrapper_detection(self):
        from papersentry.abstract_candidates import is_wiley_toc_cover_wrapper

        # Positive cases: Wiley TOC/cover patterns
        self.assertTrue(is_wiley_toc_cover_wrapper(
            "The Synergy of Multiple Polarization (Adv. Energy Mater. 22/2026)",
            "10.1002/aenm.70999",
        ))
        self.assertTrue(is_wiley_toc_cover_wrapper(
            "Bright Photoluminescence (Adv. Mater. 33/2026)",
            "10.1002/adma.202600123",
        ))
        self.assertTrue(is_wiley_toc_cover_wrapper(
            "Flexible Electronics (Adv. Funct. Mater. 15/2026)",
            "10.1002/adfm.202600123",
        ))
        self.assertTrue(is_wiley_toc_cover_wrapper(
            "Nanotechnology Breakthrough (Adv. Sci. 8/2026)",
            "10.1002/advs.202600123",
        ))

        # Negative cases: non-Wiley or non-TOC
        self.assertFalse(is_wiley_toc_cover_wrapper(
            "A polymer study with complete results",
            "10.1002/aenm.70999",
        ))
        self.assertFalse(is_wiley_toc_cover_wrapper(
            "The Synergy of Multiple Polarization (Adv. Energy Mater. 22/2026)",
            "10.1038/s41586-026-00001",
        ))
        self.assertFalse(is_wiley_toc_cover_wrapper(
            "Regular article title",
            "10.1021/acs.macromol.1c02345",
        ))

    def test_extract_related_doi_from_errors(self):
        from papersentry.abstract_candidates import extract_related_doi_from_errors

        errors = [
            "openalex: description refers to a different research DOI: 10.1002/aenm.202600456",
            "rss:content: some other error",
        ]
        self.assertEqual(
            extract_related_doi_from_errors(errors),
            "10.1002/aenm.202600456",
        )

        # No related DOI in errors
        self.assertEqual(extract_related_doi_from_errors(["rss:content: error"]), "")
        self.assertEqual(extract_related_doi_from_errors([]), "")

    def test_reject_linked_article_blurb_extracts_article_number(self):
        from papersentry.abstract_metadata import _reject_linked_article_blurb

        # Article with "In article number" pattern
        text = (
            "In article number e70892, Pengfei Liu, Shuoyang Qiu, and co-workers "
            "constructed a novel self-stacked structure for electromagnetic absorption."
        )
        cleaned, error, article_number = _reject_linked_article_blurb(text, "10.1002/aenm.70999")
        self.assertEqual(article_number, "e70892")
        self.assertEqual(cleaned, text)  # No DOI pattern, so text is kept
        self.assertEqual(error, "")

        # Article with DOI pattern
        text_with_doi = (
            "In their research article (doi: 10.1002/aenm.202600456), "
            "the authors describe a related material."
        )
        cleaned2, error2, article_number2 = _reject_linked_article_blurb(
            text_with_doi, "10.1002/aenm.70999",
        )
        self.assertEqual(cleaned2, "")
        self.assertIn("10.1002/aenm.202600456", error2)
        self.assertEqual(article_number2, "")

    def test_related_doi_candidate_has_correct_source(self):
        from papersentry.abstract_candidates import evaluate_candidate, source_rank

        candidate = evaluate_candidate(
            "We report a complete polymer study with controlled synthesis.",
            "related_doi:openalex",
            title="Target article",
            confidence=0.88,
            boundary="explicit",
        )
        self.assertEqual(candidate.source, "related_doi:openalex")
        self.assertEqual(candidate.source_rank, source_rank("related_doi:openalex"))
        self.assertGreater(candidate.source_rank, 80)

    def test_related_doi_source_profile_has_warning(self):
        from papersentry.abstract_candidates import source_profile

        profile = source_profile("related_doi:openalex")
        self.assertIn("关联 DOI", profile["label"])
        self.assertFalse(profile["official"])
        self.assertIn("关联研究论文 DOI", profile["warning"])

    def test_related_doi_fallback_uses_bound_metadata_fetcher(self):
        from papersentry.abstract_resolver import _resolve_related_doi_fallback

        related_doi = "10.1002/aenm.202600456"
        title = "Controlled polymer networks for durable energy storage"
        words = (
            "We report controlled polymer networks for durable energy storage. "
            "Mechanical measurements confirm stable recovery after repeated cycling. "
            "The resulting architecture retains performance under demanding conditions."
        ).split()
        inverted = {word: [index] for index, word in enumerate(words)}
        payload = {
            "doi": f"https://doi.org/{related_doi}",
            "title": title,
            "abstract_inverted_index": inverted,
        }
        with patch("papersentry.abstract_metadata._get_json", return_value=(payload, 200, "")):
            candidates = _resolve_related_doi_fallback(related_doi, title)

        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].source, "related_doi:openalex")
        self.assertEqual(candidates[0].quality, "complete")
        self.assertTrue(candidates[0].doi_match)

    def test_related_doi_does_not_overwrite_original_doi(self):
        """The original article DOI must never be replaced by the related DOI."""
        article = Article(
            title="Wiley TOC entry",
            summary="",
            abstract_source="none",
            abstract_quality="metadata",
            doi="10.1002/aenm.70999",
        )
        result = {
            "abstract": (
                "We report a controlled polymer synthesis using reversible ionic junctions. "
                "The resulting elastomer reaches 180 MJ m−3 toughness and recovers after "
                "1,000 cycles of mechanical deformation. This approach opens new avenues "
                "for designing next-generation biomaterials with tunable mechanical properties."
            ),
            "abstract_raw": "raw text",
            "abstract_source": "related_doi:openalex",
            "abstract_error": "",
            "rss_summary": "",
            "doi_found": "",  # Must NOT set this to the related DOI
            "related_article_doi": "10.1002/aenm.202600456",
            "related_article_url": "https://doi.org/10.1002/aenm.202600456",
            "related_match_reason": "Wiley TOC/cover wrapper DOI",
        }
        action, changed = _apply_resolution(article, result, force=False)
        self.assertTrue(changed)
        self.assertEqual(article.doi, "10.1002/aenm.70999")  # Original DOI preserved
        self.assertEqual(article.abstract_source, "related_doi:openalex")
        self.assertEqual(article.related_article_doi, "10.1002/aenm.202600456")
        self.assertEqual(article.related_article_url, "https://doi.org/10.1002/aenm.202600456")
        self.assertEqual(article.related_match_reason, "Wiley TOC/cover wrapper DOI")


if __name__ == "__main__":
    unittest.main()
