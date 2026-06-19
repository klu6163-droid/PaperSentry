"""Safe Markdown rendering for generated PaperSentry reports."""

import bleach
import markdown


ALLOWED_TAGS = {
    "a", "blockquote", "br", "code", "em", "h1", "h2", "h3", "h4",
    "hr", "li", "ol", "p", "pre", "strong", "ul",
}
ALLOWED_ATTRIBUTES = {
    "a": ["href", "rel", "target", "title"],
}
ALLOWED_PROTOCOLS = {"http", "https", "mailto"}


def _secure_external_links(attrs: dict, new: bool = False) -> dict:
    """Open report links safely without giving the target page opener access."""
    attrs[(None, "target")] = "_blank"
    attrs[(None, "rel")] = "noopener noreferrer"
    return attrs


def render_report_markdown(content: str) -> str:
    """Render report Markdown and sanitize untrusted feed text."""
    rendered = markdown.markdown(content, extensions=["extra", "sane_lists"])
    cleaned = bleach.clean(
        rendered,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRIBUTES,
        protocols=ALLOWED_PROTOCOLS,
        strip=True,
    )
    linked = bleach.linkify(
        cleaned,
        callbacks=[_secure_external_links],
        skip_tags={"code", "pre"},
    )
    return bleach.clean(
        linked,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRIBUTES,
        protocols=ALLOWED_PROTOCOLS,
        strip=True,
    )
