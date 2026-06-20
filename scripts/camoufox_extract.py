"""Launch a configured browser executable and return public page HTML as JSON.

This script is intentionally small and isolated so the main app can invoke it
with a separate Playwright-compatible Python. It never clicks, logs in, reuses
cookies, solves challenges, downloads PDFs, or writes to the database.
"""

from __future__ import annotations

import argparse
import json
import re
import sys


_ACCESS_RESTRICTED = re.compile(
    r"just a moment|cf-challenge|enable javascript and cookies|captcha|verify you are human|access denied|"
    r"log in to access|sign in to access|subscribe to access|subscription required|"
    r"institutional access required|access through your institution",
    re.I,
)
# Final URLs that indicate the request was bounced to an interstitial
# challenge/CDN wall rather than the real article page.
_CHALLENGE_URL = re.compile(r"/cdn-cgi/challenge|challenges\.cloudflare\.com|/cdn-cgi/", re.I)

def _emit(payload: dict) -> None:
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    sys.stdout.buffer.write(data + b"\n")
    sys.stdout.buffer.flush()


def main() -> int:
    parser = argparse.ArgumentParser(description="Extract one public article page with a configured browser")
    parser.add_argument("--url", required=True)
    parser.add_argument("--title", default="")
    parser.add_argument("--doi", default="")
    parser.add_argument("--executable", required=True)
    parser.add_argument("--timeout", type=int, default=45)
    args = parser.parse_args()

    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        _emit({"status": "error", "error": f"playwright_import_error: {type(exc).__name__}: {exc}"})
        return 0

    timeout_ms = max(5, args.timeout) * 1000
    browser = None
    try:
        with sync_playwright() as playwright:
            browser = playwright.firefox.launch(
                executable_path=args.executable,
                headless=True,
            )
            context = browser.new_context(
                accept_downloads=False,
                ignore_https_errors=False,
                java_script_enabled=True,
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:135.0) "
                    "Gecko/20100101 Firefox/135.0"
                ),
            )
            page = context.new_page()
            page.set_default_timeout(timeout_ms)
            response = page.goto(args.url, wait_until="domcontentloaded", timeout=timeout_ms)
            try:
                page.wait_for_load_state("networkidle", timeout=min(timeout_ms, 12000))
            except PlaywrightTimeoutError:
                pass
            final_url = page.url
            status_code = response.status if response is not None else None

            # Cheap early signal: a 401/403 response, or a redirect to a
            # CDN/challenge interstitial, means this is not a public article
            # page. Return immediately without waiting for the content to
            # finish loading or probing selectors that may throw.
            redirected_to_challenge = bool(_CHALLENGE_URL.search(final_url or ""))
            if status_code in {401, 403} or redirected_to_challenge:
                _emit({
                    "status": "access_restricted",
                    "status_code": status_code,
                    "final_url": final_url,
                    "title": "",
                    "error": "access_restricted: "
                    + ("http_status" if status_code in {401, 403} else "challenge_redirect"),
                })
                return 0

            # Pull title + visible body text. On challenge/login walls these
            # calls frequently time out or raise; in that case treat the page
            # as access-restricted rather than a generic browser error so it
            # stays auditable as an access-control outcome.
            title = ""
            body_text = ""
            try:
                title = page.title()
                body_text = (
                    page.locator("body").inner_text(timeout=3000)
                    if page.locator("body").count()
                    else ""
                )
            except Exception:
                _emit({
                    "status": "access_restricted",
                    "status_code": status_code,
                    "final_url": final_url,
                    "title": title,
                    "error": "access_restricted: title/body probe failed (likely challenge or login wall)",
                })
                return 0

            html = page.content()
            if _ACCESS_RESTRICTED.search(f"{title} {body_text[:5000]}"):
                _emit({
                    "status": "access_restricted",
                    "status_code": status_code,
                    "final_url": final_url,
                    "title": title,
                    "error": "access_restricted: challenge/login/subscription text",
                })
                return 0
            images = page.locator("img").evaluate_all(
                """elements => elements.slice(0, 200).map(image => ({
                    src: image.currentSrc || image.src || '',
                    natural_width: image.naturalWidth || 0,
                    natural_height: image.naturalHeight || 0,
                    complete: Boolean(image.complete),
                }))"""
            )
            _emit({
                "status": "ok",
                "status_code": status_code,
                "final_url": final_url,
                "title": title,
                "html": html,
                "images": images,
            })
            return 0
    except PlaywrightTimeoutError:
        _emit({"status": "error", "error": f"timeout: {args.timeout}s"})
        return 0
    except Exception as exc:
        _emit({"status": "error", "error": f"browser_error: {type(exc).__name__}: {exc}"})
        return 0
    finally:
        try:
            if browser is not None:
                browser.close()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())