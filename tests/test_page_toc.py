import unittest

from papersentry.page_toc_workflow import extract_official_page_toc_candidates
from papersentry.parser import _remote_toc_candidates


class PageTocTests(unittest.TestCase):
    def test_sciencedirect_candidates_require_exact_pii_link(self):
        candidates = _remote_toc_candidates(
            "https://www.sciencedirect.com/science/article/pii/S1234567890123456"
        )
        self.assertEqual(len(candidates), 2)
        self.assertTrue(candidates[0].endswith("-ga1_lrg.jpg"))
        self.assertEqual(_remote_toc_candidates("https://example.com/article/1"), [])
    def test_citation_image_is_accepted(self):
        html = '<meta name="citation_image" content="/media/article-figure.png">'
        candidates = extract_official_page_toc_candidates(
            html,
            "https://publisher.example/article/1",
            "10.1234/example.1",
        )
        self.assertEqual(candidates, [{
            "source": "article_meta:citation_image",
            "url": "https://publisher.example/media/article-figure.png",
        }])

    def test_nature_doi_bound_open_graph_image_is_accepted(self):
        html = (
            '<meta property="og:image" content="https://media.springernature.com/image/'
            'art%3A10.1038%2Fs41928-026-01654-9/Fig1.png">'
        )
        candidates = extract_official_page_toc_candidates(
            html,
            "https://www.nature.com/articles/s41928-026-01654-9",
            "10.1038/s41928-026-01654-9",
        )
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["source"], "article_meta:og:image")

    def test_generic_open_graph_logo_is_rejected(self):
        html = (
            '<meta property="og:image" '
            'content="https://publisher.example/static/site-logo.png">'
        )
        candidates = extract_official_page_toc_candidates(
            html,
            "https://publisher.example/article/1",
            "10.1234/example.1",
        )
        self.assertEqual(candidates, [])

    def test_scholarly_article_jsonld_image_is_accepted(self):
        html = '''<script type="application/ld+json">{
          "@type": "ScholarlyArticle",
          "image": {"url": "https://publisher.example/media/figure.jpg"}
        }</script>'''
        candidates = extract_official_page_toc_candidates(
            html,
            "https://publisher.example/article/1",
            "10.1234/example.1",
        )
        self.assertEqual(candidates[0]["source"], "json_ld:image")


if __name__ == "__main__":
    unittest.main()
