"""Feed error classification helpers."""

from dataclasses import dataclass

from .models import Feed


@dataclass(frozen=True)
class FeedErrorInfo:
    kind: str
    label: str
    message: str

    @property
    def is_limited(self) -> bool:
        return self.kind == "limited"

    @property
    def is_error(self) -> bool:
        return self.kind == "error"


def classify_feed_error(feed: Feed) -> FeedErrorInfo | None:
    """Classify the latest feed error for user-facing reporting."""
    error = (feed.last_error or "").strip()
    if not error:
        return None

    feed_text = f"{feed.title} {feed.category} {feed.url}".lower()
    error_text = error.lower()

    if (
        "acs publications" in feed_text
        and ("http 403" in error_text or "forbidden" in error_text)
    ):
        return FeedErrorInfo(
            kind="limited",
            label="访问受限",
            message="ACS RSS 返回 403，通常是来源站点限制，不代表程序崩溃。",
        )

    return FeedErrorInfo(kind="error", label="抓取失败", message=error)
