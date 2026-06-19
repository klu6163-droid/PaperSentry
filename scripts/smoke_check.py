"""Offline smoke checks for PaperSentry core logic.

This script uses an in-memory SQLite database. It does not touch the real
PaperSentry database or make network requests.
"""

from pathlib import Path
import sys

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from papersentry.models import Article, Base, Feed, PreferenceProfile, UserAction
from papersentry.parser import (
    _extract_image,
    _extract_summary,
    _is_metadata_only_summary,
    _remote_toc_candidates,
    classify_abstract_quality,
    classify_content_kind,
    clean_abstract_text,
    extract_doi_from_text,
    is_valid_abstract,
)
from papersentry.abstract_resolver import (
    extract_abstract_section_from_text,
    extract_abstract_section_from_soup,
    _detect_publisher,
)
from bs4 import BeautifulSoup
from papersentry.feeds import find_duplicate_feeds, load_feeds_yaml
from papersentry.markdown_utils import render_report_markdown
from papersentry.preference import record_action_with_session
from papersentry.scorer import compute_relevance_score, score_article
from papersentry.time_utils import day_bounds_local_naive, now_local_naive


def main() -> None:
    now = now_local_naive()
    start, end = day_bounds_local_naive(now.date().isoformat())
    assert start <= now < end, "local day bounds should contain current time"

    rendered_report = render_report_markdown(
        "# Daily report\n\n- Item one\n- Item two\n\n<script>alert('x')</script>"
    )
    assert "<h1>Daily report</h1>" in rendered_report
    assert "<ul>" in rendered_report
    assert "<script" not in rendered_report

    duplicates = find_duplicate_feeds(load_feeds_yaml())
    assert not duplicates["urls"] and not duplicates["titles"], duplicates

    toc_url = _extract_image({
        "link": "https://example.test/article",
        "content": [{"value": '<p><img src="/toc.png"></p>'}],
    })
    assert toc_url == "https://example.test/toc.png"

    protocol_relative_toc = _extract_image({
        "link": "http://example.test/article",
        "summary": '<img src="//cdn.example.test/toc.png">',
    })
    assert protocol_relative_toc == "https://cdn.example.test/toc.png"

    remote_candidates = _remote_toc_candidates(
        "https://www.sciencedirect.com/science/article/pii/S2211285526003113"
    )
    assert remote_candidates == [
        "https://ars.els-cdn.com/content/image/"
        "1-s2.0-S2211285526003113-ga1_lrg.jpg",
        "https://ars.els-cdn.com/content/image/"
        "1-s2.0-S2211285526003113-fx1_lrg.jpg",
    ]

    wiley_data = _extract_summary({
        "summary": "Example Journal, Volume 12, Issue 3, June 2026.",
        "content": [{
            "value": (
                "Editorial teaser.\n\nABSTRACT\n"
                "This is the real abstract describing the study and its results. "
                "The authors report a reproducible method and compare it with controls."
            ),
        }],
    })
    assert isinstance(wiley_data, dict), "_extract_summary should return dict"
    wiley_summary = wiley_data["summary"]
    assert wiley_summary.startswith("This is the real abstract")
    assert "Volume 12" not in wiley_summary

    sciencedirect_data = _extract_summary({
        "summary": (
            "<p>Publication date: June 2026</p>"
            "<p><b>Source:</b> Example Journal, Volume 4</p>"
            "<p>Author(s): Jane Doe, John Doe</p>"
        ),
    })
    assert sciencedirect_data["summary"] == ""
    assert _is_metadata_only_summary(
        "Publication date: June 2026 Source: Example Journal Author(s): Jane Doe"
    )

    nature_data = _extract_summary({
        "summary": (
            "<p>Nature Example, Published online: 17 June 2026; "
            "doi:10.1000/example</p>"
            "The authors report the actual scientific finding in this sentence."
        ),
    })
    assert nature_data["summary"] == ""
    assert nature_data["rss_summary"] == (
        "The authors report the actual scientific finding in this sentence."
    )
    assert nature_data["abstract_quality"] == "short"

    truncated_data = _extract_summary({
        "summary": (
            "Significance Highly polymorphic class I MHC proteins bind and present peptides "
            "to T cell receptors of the immune system. Here, we show that the two ..."
        ),
    })
    assert truncated_data["summary"] == ""
    assert truncated_data["rss_summary"].endswith("...")
    assert truncated_data["abstract_quality"] == "truncated"

    assert classify_abstract_quality("Example Journal, Volume 12, Issue 3, June 2026.") == "metadata"
    assert classify_content_kind("Issue Information") == "issue"
    assert classify_content_kind("In This Issue") == "issue"
    assert classify_content_kind("Erratum: corrected spectra") == "notice"
    assert classify_content_kind("Tough polyurethane elastomers") == "article"

    aps_data = _extract_summary({
        "content": [{"value": (
            "<p>Author(s): Jane Doe and John Doe</p>"
            "<p>This study describes a complete first sentence. The feed then cuts off "
            "the scientific result before the final comparison ...</p>"
            "<p>[Phys. Rev. E 113, 064137] Published Wed Jun 17, 2026</p>"
        )}],
    })
    assert aps_data["summary"] == ""
    assert aps_data["abstract_quality"] == "truncated"
    assert "Phys. Rev." not in aps_data["rss_summary"]

    # ======== 摘要清洗安全测试 ========

    # 1. 含 DOI 的摘要：DOI 不应被删除
    doi_abstract = (
        "This study reports the synthesis of novel copolymers. "
        "DOI: 10.1021/acs.macromol.1c02345. "
        "The material shows improved toughness and self-healing capability."
    )
    cleaned_doi = clean_abstract_text(doi_abstract)
    assert "10.1021/acs.macromol.1c02345" in cleaned_doi, \
        f"DOI should be preserved in abstract, got: {cleaned_doi[:200]}"
    assert "improved toughness" in cleaned_doi, \
        "Content after DOI should be preserved"

    # 2. 含化学式和离子的摘要
    chem_abstract = (
        "FeCl4−, Fe3+, Cl−, PVDF, β-phase, PEDOT:PSS were investigated "
        "as candidate materials for flexible energy storage devices."
    )
    cleaned_chem = clean_abstract_text(chem_abstract)
    assert "FeCl4−" in cleaned_chem, f"Chemical formula should be preserved: {cleaned_chem}"
    assert "Fe3+" in cleaned_chem, f"Ion symbol should be preserved: {cleaned_chem}"
    assert "Cl−" in cleaned_chem, f"Chloride ion should be preserved: {cleaned_chem}"
    assert "PEDOT:PSS" in cleaned_chem, f"Polymer abbreviation should be preserved: {cleaned_chem}"
    assert "β-phase" in cleaned_chem, f"Greek letter should be preserved: {cleaned_chem}"

    # 3. 含括号和单位的摘要
    unit_abstract = (
        "The elastomer exhibits high toughness (156.2 MJ m−3), "
        "tensile strength (59.9 MPa), and excellent recovery (>95%)."
    )
    cleaned_unit = clean_abstract_text(unit_abstract)
    assert "(156.2 MJ m−3)" in cleaned_unit, f"Brackets and units should be preserved: {cleaned_unit}"
    assert "(59.9 MPa)" in cleaned_unit, f"MPa unit should be preserved: {cleaned_unit}"
    assert ">95%" in cleaned_unit, f"Percentage should be preserved: {cleaned_unit}"

    # 4. 含希腊字母和特殊字符的摘要
    greek_abstract = (
        "The β-sheet structure enables π–π stacking interactions, "
        "while αvβ6-integrin binding was confirmed by ¹H NMR. "
        "Treatment with 177Lu-DOTATATE showed promising results."
    )
    cleaned_greek = clean_abstract_text(greek_abstract)
    assert "β-sheet" in cleaned_greek, f"Beta sheet should be preserved: {cleaned_greek}"
    assert "π–π" in cleaned_greek, f"Pi-pi stacking should be preserved: {cleaned_greek}"
    assert "αvβ6-integrin" in cleaned_greek, f"Integrin name should be preserved: {cleaned_greek}"
    assert "¹H NMR" in cleaned_greek, f"NMR notation should be preserved: {cleaned_greek}"
    assert "177Lu-DOTATATE" in cleaned_greek, f"Radiopharmaceutical should be preserved: {cleaned_greek}"

    # 5. 多句长摘要不应被截断为第一句
    long_abstract = (
        "Polyurethane elastomers are widely used in biomedical applications. "
        "However, their mechanical properties often degrade under physiological conditions. "
        "Here we report a novel strategy incorporating ionic crosslinks into the hard segment. "
        "The resulting materials exhibit unprecedented toughness exceeding 200 MJ/m3. "
        "This approach opens new avenues for designing next-generation biomaterials."
    )
    cleaned_long = clean_abstract_text(long_abstract)
    assert "However" in cleaned_long, "Second sentence should be preserved"
    assert "unprecedented toughness" in cleaned_long, "Third sentence should be preserved"
    assert "new avenues" in cleaned_long, "Last sentence should be preserved"

    # 6. is_valid_abstract 测试
    assert not is_valid_abstract(""), "Empty string should be invalid"
    assert not is_valid_abstract("Short"), "Short text should be invalid"
    assert not is_valid_abstract("10.1021/acs.macromol.1c02345"), "Pure DOI should be invalid"
    assert is_valid_abstract(doi_abstract), "DOI-containing abstract should be valid"
    assert is_valid_abstract(chem_abstract), "Chemical abstract should be valid"
    assert is_valid_abstract(long_abstract), "Multi-sentence abstract should be valid"

    # 7. extract_doi_from_text 不修改原文
    original = "See DOI: 10.1021/acs.xxx for details. The material is strong."
    doi = extract_doi_from_text(original)
    assert doi == "10.1021/acs.xxx", f"DOI extraction failed: {doi}"
    assert original == "See DOI: 10.1021/acs.xxx for details. The material is strong.", \
        "extract_doi_from_text should not modify the input"

    # 8. _extract_summary 返回 dict
    summary_data = _extract_summary({
        "abstract": "This is a valid abstract about polyurethane materials with sufficient length for validation purposes. The study demonstrates significant improvements in mechanical properties.",
    })
    assert isinstance(summary_data, dict), "_extract_summary should return a dict"
    assert "summary" in summary_data, "Result should have 'summary' key"
    assert "abstract_raw" in summary_data, "Result should have 'abstract_raw' key"
    assert "abstract_source" in summary_data, "Result should have 'abstract_source' key"
    assert summary_data["summary"], "Summary should be non-empty for valid input"
    assert summary_data["abstract_source"] != "none", f"Source should be set, got: {summary_data['abstract_source']}"

    # 9. extract_abstract_section_from_text 测试
    # 多段 Abstract 后跟 Introduction
    text_with_sections = (
        "Title: Some Paper\n\n"
        "Abstract\n"
        "Polyurethane elastomers are widely used in biomedical applications. "
        "However, their mechanical properties often degrade under physiological conditions. "
        "Here we report a novel strategy incorporating ionic crosslinks into the hard segment. "
        "The resulting materials exhibit unprecedented toughness exceeding 200 MJ/m3.\n\n"
        "Introduction\n"
        "Polymeric materials have been extensively studied..."
    )
    section = extract_abstract_section_from_text(text_with_sections)
    assert "Polyurethane elastomers" in section, f"Should extract abstract text: {section[:100]}"
    assert "unprecedented toughness" in section, "Should include full abstract"
    assert "Polymeric materials" not in section, "Should stop at Introduction"

    # 短文本（<120 字）应返回空
    short_text = "Abstract\nShort summary.\nIntroduction\nMore text."
    assert extract_abstract_section_from_text(short_text) == "", "Short abstract should return empty"

    # 无 Abstract 标题应返回空
    no_abstract = "Introduction\nSome text without abstract heading."
    assert extract_abstract_section_from_text(no_abstract) == "", "No abstract heading should return empty"

    # 10. extract_abstract_section_from_soup 测试
    html = """
    <html><body>
    <h2>Abstract</h2>
    <p>We developed a novel hydrogel with exceptional mechanical properties.
    The material shows high toughness (156.2 MJ m−3) and self-healing capability.
    This approach opens new avenues for biomedical applications.</p>
    <h2>Introduction</h2>
    <p>Hydrogels are widely studied...</p>
    </body></html>
    """
    soup = BeautifulSoup(html, "html.parser")
    soup_section = extract_abstract_section_from_soup(soup)
    assert "novel hydrogel" in soup_section, f"Should extract from soup: {soup_section[:100]}"
    assert "Hydrogels are widely" not in soup_section, "Should stop at Introduction heading"

    # 11. _detect_publisher 测试
    assert _detect_publisher("https://www.science.org/doi/10.1126/sciadv.xyz") == "aaas"
    assert _detect_publisher("https://www.nature.com/articles/s41563-026-02345") == "nature"
    assert _detect_publisher("https://onlinelibrary.wiley.com/doi/10.1002/adfm.2026001") == "wiley"
    assert _detect_publisher("https://pubs.acs.org/doi/10.1021/acs.macromol.1c02345") == "acs"
    assert _detect_publisher("https://www.pnas.org/doi/10.1073/pnas.2601234123") == "pnas"
    assert _detect_publisher("https://example.com/article") == "unknown"

    relevance, reason, matched = compute_relevance_score(
        "Ionic polyurethane microphase separation hydrogel",
        "Stretchable electronics based on conductive hydrogel and SAXS analysis.",
    )
    assert relevance >= 10, f"expected high relevance, got {relevance}: {reason}"
    assert "polyurethane" in matched.lower(), "expected polyurethane keyword match"

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    SessionLocal = sessionmaker(
        autocommit=False,
        autoflush=False,
        bind=engine,
        expire_on_commit=False,
    )
    Base.metadata.create_all(bind=engine)

    session = SessionLocal()
    try:
        feed = Feed(
            title="Macromolecules",
            category="ACS Publications",
            url="https://example.test/rss",
            html_url="https://example.test",
            active=True,
            created_at=now,
            updated_at=now,
        )
        session.add(feed)
        session.flush()

        article = Article(
            feed_id=feed.id,
            title="Ionic polyurethane microphase separation hydrogel",
            title_zh="离子型聚氨酯微相分离水凝胶",
            link="https://example.test/article",
            guid="smoke-article",
            summary="Conductive hydrogel for stretchable electronics.",
            status="unread",
            created_at=now,
            updated_at=now,
        )
        session.add(article)
        session.flush()

        score_article(article, session)
        assert article.final_score >= 10, f"expected high final score, got {article.final_score}"

        article.status = "ignored"
        record_action_with_session(
            session,
            article,
            "bulk_ignore_unread_in_feed",
            learn_as="ignore",
        )
        session.flush()

        actions = session.query(UserAction).all()
        prefs = session.query(PreferenceProfile).all()
        assert len(actions) == 1, f"expected 1 action, got {len(actions)}"
        assert prefs, "expected preference profiles from bulk learning"
        assert any(pref.weight < 0 for pref in prefs), "expected negative preference weight"
    finally:
        session.close()

    print("[OK] smoke check passed")


if __name__ == "__main__":
    main()
