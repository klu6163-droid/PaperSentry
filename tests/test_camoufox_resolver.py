import unittest
from unittest.mock import Mock, patch
import sys

from papersentry.camoufox_resolver import (
    extract_browser_metadata_from_html,
    run_camoufox_extractor,
)
from papersentry.config import settings


ACS_TITLE = "Covalent Adaptable Networks with Dynamic Sulfur Bonds"
ACS_DOI = "10.1021/acs.macromol.6c00322"
ACS_URL = f"https://pubs.acs.org/doi/{ACS_DOI}"
ABSTRACT = (
    "We report covalent adaptable polymer networks that combine rapid stress relaxation with high tensile toughness. "
    "Small-angle scattering confirms a stable microphase morphology after repeated thermal cycling. "
    "The resulting materials preserve elastic recovery while enabling closed-loop reprocessing under mild conditions."
)


class CamoufoxResolverTests(unittest.TestCase):
    def test_extractor_is_disabled_by_default_without_explicit_run(self):
        with (
            patch.object(settings, "CAMOUFOX_ENABLED", False),
            patch.object(settings, "CAMOUFOX_PYTHON", sys.executable),
            patch.object(settings, "CAMOUFOX_EXECUTABLE", sys.executable),
            patch("papersentry.camoufox_resolver.subprocess.run") as run,
        ):
            payload, error = run_camoufox_extractor(ACS_URL, ACS_TITLE, ACS_DOI)

        self.assertIsNone(payload)
        self.assertEqual(error, "browser fallback disabled")
        run.assert_not_called()

    def test_explicit_run_can_use_configured_paths_while_default_disabled(self):
        completed = Mock(
            stdout=b'{"status":"ok","html":"<html></html>","final_url":"https://pubs.acs.org/doi/10.1021/acs.macromol.6c00322"}',
            stderr=b"",
        )
        with (
            patch.object(settings, "CAMOUFOX_ENABLED", False),
            patch.object(settings, "CAMOUFOX_PYTHON", sys.executable),
            patch.object(settings, "CAMOUFOX_EXECUTABLE", sys.executable),
            patch("papersentry.camoufox_resolver.subprocess.run", return_value=completed) as run,
        ):
            payload, error = run_camoufox_extractor(
                ACS_URL,
                ACS_TITLE,
                ACS_DOI,
                explicit_run=True,
            )

        self.assertEqual(error, "")
        self.assertEqual(payload["status"], "ok")
        run.assert_called_once()

    def test_acs_abstract_section_and_doi_bound_image_are_extracted(self):
        html = f'''
        <html><head>
          <meta name="citation_title" content="{ACS_TITLE}">
          <meta property="og:description" content="{ABSTRACT}">
          <meta property="og:image" content="https://pubs.acs.org/social.jpeg_v03">
        </head><body>
          <div class="article_abstract">
            AbstractClick to copy section linkSection link copied!
            <p>High Resolution Image Download MS PowerPoint Slide</p>
            <img src="/cms/{ACS_DOI}/asset/images/medium/ma6c00322_0010.gif">
            <p>{ABSTRACT}</p>
            <h2>License</h2><p>This is license text.</p><h2>Subjects</h2><p>Polymers</p>
          </div>
        </body></html>
        '''
        result = extract_browser_metadata_from_html(
            html,
            final_url=ACS_URL,
            title=ACS_TITLE,
            doi=ACS_DOI,
            status_code=200,
        ).to_dict()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["abstract_source"], "publisher_browser:acs:abstract_section")
        self.assertIn("stable microphase", result["abstract"])
        self.assertNotIn("High Resolution", result["abstract"])
        self.assertNotIn("License", result["abstract"])
        self.assertEqual(result["image_source"], "publisher_browser:acs:abstract_image")
        self.assertIn("ma6c00322_0010.gif", result["image_url"])

    def test_browser_loaded_acs_image_is_accepted_as_validation_evidence(self):
        image_url = f"https://pubs.acs.org/cms/{ACS_DOI}/asset/images/medium/ma6c00322_0010.gif"
        html = f'''<html><head>
          <meta name="citation_title" content="{ACS_TITLE}">
          <meta property="og:description" content="{ABSTRACT}">
        </head><body><section class="article_abstract"><p>{ABSTRACT}</p>
          <img src="{image_url}">
        </section></body></html>'''
        result = extract_browser_metadata_from_html(
            html,
            final_url=ACS_URL,
            title=ACS_TITLE,
            doi=ACS_DOI,
            status_code=200,
            browser_images=[{
                "src": image_url,
                "natural_width": 500,
                "natural_height": 259,
                "complete": True,
            }],
        ).to_dict()
        self.assertTrue(result["image_browser_validated"])
        self.assertEqual(result["image_width"], 500)
        self.assertEqual(result["image_height"], 259)

    def test_acs_og_description_can_be_complete_when_strict(self):
        html = f'''
        <html><head>
          <meta name="citation_title" content="{ACS_TITLE}">
          <meta property="og:description" content="{ABSTRACT}">
        </head><body><main>Article page</main></body></html>
        '''
        result = extract_browser_metadata_from_html(
            html,
            final_url=ACS_URL,
            title=ACS_TITLE,
            doi=ACS_DOI,
            status_code=200,
        ).to_dict()
        self.assertEqual(result["abstract_source"], "publisher_browser:acs:og_description")
        self.assertEqual(result["abstract_reliability"], "高")

    def test_identity_mismatch_rejects_candidates(self):
        html = '''<html><head>
        <meta name="citation_title" content="Unrelated catalyst paper">
        <meta name="citation_doi" content="10.1021/acs.macromol.wrong">
        <meta property="og:description" content="This complete abstract belongs to another paper. It must not be used for this target. The page identity does not match.">
        </head><body></body></html>'''
        result = extract_browser_metadata_from_html(
            html,
            final_url=ACS_URL,
            title=ACS_TITLE,
            doi=ACS_DOI,
            status_code=200,
        ).to_dict()
        self.assertEqual(result["status"], "identity_mismatch")
        self.assertFalse(result["abstract"])
        self.assertIn("DOI mismatch", result["error"])

    def test_access_restricted_page_is_reported(self):
        html = "<html><title>Just a moment...</title><body>Enable JavaScript and cookies to continue</body></html>"
        result = extract_browser_metadata_from_html(
            html,
            final_url=ACS_URL,
            title=ACS_TITLE,
            doi=ACS_DOI,
        ).to_dict()
        self.assertEqual(result["status"], "access_restricted")

    def test_acs_institutional_subscription_wall_is_access_restricted(self):
        # Real ACS paywall shape: page happens to carry the right citation_doi
        # (because the abstract page header still renders), but the body shows
        # an institutional-access prompt. The DOI check alone would pass, so
        # the access-restricted scan MUST run first and block extraction.
        html = f'''<html><head>
          <meta name="citation_title" content="{ACS_TITLE}">
          <meta name="citation_doi" content="{ACS_DOI}">
        </head><body>
          <div>This article is available to subscribers.
          Access through your institution to view the full text.
          Subscribe to access this content.</div>
        </body></html>'''
        result = extract_browser_metadata_from_html(
            html,
            final_url=ACS_URL,
            title=ACS_TITLE,
            doi=ACS_DOI,
            status_code=200,
        ).to_dict()
        self.assertEqual(result["status"], "access_restricted")
        self.assertFalse(result["abstract"])

    def test_acs_403_body_is_access_restricted_even_without_keyword(self):
        # A bare 403 page whose body has no subscription keyword still must not
        # yield an abstract. The subprocess short-circuits on the 403 status;
        # this fixture guards the main-process layer against a payload that
        # somehow carried html but a blocked status_code.
        html = "<html><body>Forbidden. You don't have permission to access this resource.</body></html>"
        result = extract_browser_metadata_from_html(
            html,
            final_url=ACS_URL,
            title=ACS_TITLE,
            doi=ACS_DOI,
            status_code=403,
        ).to_dict()
        # No keyword hit here and identity would pass (no citation_doi, but the
        # page also has no competing DOI), so without a status-driven guard the
        # result would be "ok" with an empty abstract. We assert it stays
        # non-ok: either access_restricted (keyword present) or, absent a
        # keyword, at minimum NOT a claimed "ok" abstract extraction.
        self.assertNotEqual(result["status"], "ok")
        self.assertFalse(result["abstract"])

    def test_challenge_redirect_payload_is_treated_as_access_restricted(self):
        # The browser subprocess returns access_restricted with a challenge
        # redirect final_url; run_camoufox_extractor must surface that status
        # rather than ok/error, and never extract an abstract from it.
        completed = Mock(
            stdout=(
                '{"status":"access_restricted","status_code":403,'
                '"final_url":"https://pubs.acs.org/cdn-cgi/challenge",'
                '"title":"","error":"access_restricted: challenge_redirect"}'
            ).encode("utf-8"),
            stderr=b"",
        )
        with (
            patch.object(settings, "CAMOUFOX_ENABLED", True),
            patch.object(settings, "CAMOUFOX_PYTHON", sys.executable),
            patch.object(settings, "CAMOUFOX_EXECUTABLE", sys.executable),
            patch("papersentry.camoufox_resolver.subprocess.run", return_value=completed),
        ):
            from papersentry.camoufox_resolver import resolve_with_camoufox
            result = resolve_with_camoufox(ACS_URL, ACS_TITLE, ACS_DOI, explicit_run=True)
        self.assertEqual(result["status"], "access_restricted")
        self.assertIn("cdn-cgi/challenge", result["final_url"])
        self.assertFalse(result["abstract"])

    def test_title_probe_failure_payload_is_access_restricted_not_error(self):
        completed = Mock(
            stdout=(
                '{"status":"access_restricted","status_code":200,'
                '"final_url":"https://pubs.acs.org/doi/10.1021/acs.macromol.6c00322",'
                '"title":"","error":"access_restricted: title/body probe failed (likely challenge or login wall)"}'
            ).encode("utf-8"),
            stderr=b"",
        )
        with (
            patch.object(settings, "CAMOUFOX_ENABLED", True),
            patch.object(settings, "CAMOUFOX_PYTHON", sys.executable),
            patch.object(settings, "CAMOUFOX_EXECUTABLE", sys.executable),
            patch("papersentry.camoufox_resolver.subprocess.run", return_value=completed),
        ):
            from papersentry.camoufox_resolver import resolve_with_camoufox
            result = resolve_with_camoufox(ACS_URL, ACS_TITLE, ACS_DOI, explicit_run=True)
        self.assertEqual(result["status"], "access_restricted")
        self.assertFalse(result["abstract"])


if __name__ == "__main__":
    unittest.main()