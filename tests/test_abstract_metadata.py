import unittest

from papersentry.abstract_candidates import (
    detect_source_conflicts,
    evaluate_candidate,
    source_profile,
)
from papersentry.abstract_metadata import (
    europe_pmc_candidate,
    figshare_candidate,
    openalex_candidate,
    reconstruct_openalex_abstract,
    semantic_scholar_candidate,
)


TITLE = "A DOI-bound research article"
DOI = "10.1234/example.1"
ABSTRACT = (
    "This study establishes a carefully controlled experimental platform for testing the proposed mechanism. "
    "Measurements across independent samples reveal a reproducible response under the specified conditions. "
    "The results provide direct evidence for the mechanism and define practical limits for future applications."
)


def _inverted(text):
    result = {}
    for index, token in enumerate(text.split()):
        result.setdefault(token, []).append(index)
    return result


class AbstractMetadataTests(unittest.TestCase):
    def test_openalex_reconstructs_exact_doi_abstract(self):
        payload = {
            "doi": f"https://doi.org/{DOI}",
            "title": TITLE,
            "abstract_inverted_index": _inverted(ABSTRACT),
        }
        candidate = openalex_candidate(payload, DOI, TITLE)
        self.assertEqual(reconstruct_openalex_abstract(payload["abstract_inverted_index"]), ABSTRACT)
        self.assertEqual(candidate.quality, "complete")
        self.assertEqual(candidate.source, "openalex")
        self.assertTrue(candidate.doi_match)

    def test_wiley_cover_and_profile_templates_are_not_abstracts(self):
        for text in (
            "Multiple Polarization In article number e70892, the authors illustrate a cover concept and its application.",
            "The cover illustrates an antenna on a human model with several decorative scientific icons.",
            '"I chose chemistry because science is fun." Find out more about Qing Tang in her Introducing Profile.',
        ):
            candidate = evaluate_candidate(
                text,
                "openalex",
                title=TITLE,
                matched_title=TITLE,
                doi_match=True,
                boundary="explicit",
            )
            self.assertNotEqual(candidate.quality, "complete")
    def test_openalex_rejects_cover_blurb_pointing_to_other_doi(self):
        payload = {
            "doi": f"https://doi.org/{DOI}",
            "title": TITLE,
            "abstract_inverted_index": _inverted(
                "Cover Feature In their Research Article (DOI: 10.9999/other.2), "
                "the authors describe a related material and its applications."
            ),
        }
        candidate = openalex_candidate(payload, DOI, TITLE)
        self.assertFalse(candidate.text_clean)
        self.assertIn("different research DOI", candidate.error)
    def test_openalex_rejects_title_mismatch_even_with_exact_doi(self):
        payload = {
            "doi": f"https://doi.org/{DOI}",
            "title": "An unrelated clinical report",
            "abstract_inverted_index": _inverted(ABSTRACT),
        }
        candidate = openalex_candidate(payload, DOI, TITLE)
        self.assertEqual(candidate.quality, "metadata")
        self.assertIn("title similarity", candidate.error)

    def test_europe_pmc_med_record_is_labeled_pubmed(self):
        payload = {"resultList": {"result": [{
            "source": "MED",
            "pmid": "123",
            "doi": DOI,
            "title": TITLE,
            "abstractText": ABSTRACT,
        }]}}
        candidate = europe_pmc_candidate(payload, DOI, TITLE)
        self.assertEqual(candidate.source, "pubmed")
        self.assertEqual(candidate.quality, "complete")

    def test_semantic_scholar_requires_exact_external_doi(self):
        payload = {
            "externalIds": {"DOI": "10.1234/wrong"},
            "title": TITLE,
            "abstract": ABSTRACT,
        }
        candidate = semantic_scholar_candidate(payload, DOI, TITLE)
        self.assertEqual(candidate.quality, "metadata")
        self.assertFalse(candidate.doi_match)

    def test_figshare_accepts_exact_journal_contribution_description(self):
        search = [{"id": 7, "resource_doi": DOI, "resource_title": TITLE}]
        detail = {
            "id": 7,
            "resource_doi": DOI,
            "resource_title": TITLE,
            "defined_type_name": "journal contribution",
            "description": ABSTRACT,
            "url_public_html": "https://acs.figshare.com/articles/journal_contribution/example/7",
            "files": [{"name": "supporting_information.pdf"}],
        }
        candidate = figshare_candidate(search, detail, DOI, TITLE)
        self.assertEqual(candidate.source, "figshare:publisher")
        self.assertEqual(candidate.quality, "complete")
        self.assertNotIn("supporting_information.pdf", candidate.text_clean)

    def test_figshare_rejects_supplementary_record(self):
        search = [{"id": 8, "resource_doi": DOI}]
        detail = {
            "id": 8,
            "resource_doi": DOI,
            "resource_title": f"Supporting Information for {TITLE}",
            "defined_type_name": "journal contribution",
            "description": ABSTRACT,
        }
        candidate = figshare_candidate(search, detail, DOI, TITLE)
        self.assertFalse(candidate.text_clean)
        self.assertEqual(candidate.quality, "metadata")

    def test_source_profile_marks_nonofficial_source(self):
        profile = source_profile("openalex")
        self.assertEqual(profile["label"], "OpenAlex")
        self.assertEqual(profile["reliability"], "中")
        self.assertFalse(profile["official"])
        self.assertIn("需要核对", profile["warning"])

    def test_complete_subset_is_not_reported_as_conflict(self):
        full = evaluate_candidate(
            ABSTRACT,
            "pubmed",
            title=TITLE,
            matched_title=TITLE,
            doi_match=True,
            boundary="explicit",
        )
        subset = evaluate_candidate(
            "Measurements across independent samples reveal a reproducible response "
            "under the specified conditions. The results provide direct evidence for "
            "the mechanism and define practical limits for future applications.",
            "openalex",
            title=TITLE,
            matched_title=TITLE,
            doi_match=True,
            boundary="explicit",
        )
        self.assertEqual(detect_source_conflicts(full, [full, subset]), [])
    def test_materially_different_complete_sources_are_flagged(self):
        official = evaluate_candidate(
            ABSTRACT,
            "article_meta:citation_abstract",
            title=TITLE,
            boundary="explicit",
        )
        different = evaluate_candidate(
            "We investigate stellar magnetic fields using a new telescope survey. "
            "Observations of distant galaxies establish a population-level trend. "
            "The resulting catalogue supports future studies of cosmic evolution.",
            "openalex",
            title=TITLE,
            matched_title=TITLE,
            doi_match=True,
            boundary="explicit",
        )
        conflicts = detect_source_conflicts(official, [official, different])
        self.assertEqual(len(conflicts), 1)
        self.assertIn("存在差异", conflicts[0])

if __name__ == "__main__":
    unittest.main()
