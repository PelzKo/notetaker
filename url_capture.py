"""Detect URL-only messages and fetch their <title> for nicer task titles."""
import html
import re
import time

import httpx

URL_RE = re.compile(r"https?://\S+")
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
MAX_BYTES = 512 * 1024  # the title is near the top; never download whole files
MAX_SECONDS = 8
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml",
}


def detect_url_only(text: str) -> str | None:
    """Return the URL if the message is just a single URL (with no surrounding text)."""
    s = text.strip().rstrip(".,;:!?)\"'")
    m = URL_RE.fullmatch(s)
    return m.group(0) if m else None


def fetch_title(url: str) -> str | None:
    """Return the page title, reading only as much of the page as needed."""
    deadline = time.monotonic() + MAX_SECONDS
    try:
        with httpx.stream("GET", url, headers=HEADERS, follow_redirects=True, timeout=5.0) as resp:
            resp.raise_for_status()
            if "html" not in resp.headers.get("content-type", "html").lower():
                return None
            body = b""
            for chunk in resp.iter_bytes():
                body += chunk
                if b"</title>" in body.lower() or len(body) > MAX_BYTES or time.monotonic() > deadline:
                    break
            m = TITLE_RE.search(body.decode(resp.encoding or "utf-8", errors="replace"))
            if not m:
                return None
            title = re.sub(r"\s+", " ", html.unescape(m.group(1))).strip()
            return title[:200] or None
    except Exception:
        return None
