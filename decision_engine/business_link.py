"""
The business's own link in a check-up (website, LinkedIn, Instagram,
TikTok Shop, Etsy store, ...).

A UX review (5 December 2026) found the check-up never asked which business
it was about: someone wrote "LinkedIn" and the advice could not be about
their actual page. Now the page asks for a link, and this module:
  1. checks it looks like a web address (clean_link);
  2. reads the page's title and visible text, safely (read_link): public
     addresses only, also after redirects, 12 seconds and 1.5 MB at most;
  3. turns it into notes for the analysis (link_notes): what the page says,
     or, if it could not be opened (many social sites need a login), a note
     that nothing is known from it, so the model does not guess;
  4. writes the "Based on: ..." line shown on the result (based_on_line).
"""
import logging
import re
from urllib.parse import urlparse

import httpx

from decision_engine.tool_discovery import _only_public_requests, fetch_page

logger = logging.getLogger(__name__)

# Longest wait for the page, and how much of its text the analysis gets.
LINK_SECONDS = 12.0
LINK_TEXT_CHARS = 4000
# Fewer words than this and the page is treated as unread (a login wall or
# a page built entirely by JavaScript).
MIN_PAGE_WORDS = 30
# Sent with the request so site owners can see who visited.
USER_AGENT = "Mozilla/5.0 (compatible; LavooCheckup/1.0; +https://lavoo.io)"


def clean_link(raw: str | None) -> str | None:
    """
    The link as a full web address, or None when none was given.
    Raises ValueError (with words for the page) when it isn't a web address.
    """
    # 1. Nothing typed.
    link = (raw or "").strip()
    if not link:
        return None
    # 2. "mybusiness.com" -> "https://mybusiness.com".
    if not re.match(r"^https?://", link, re.IGNORECASE):
        link = "https://" + link
    # 3. A host with a dot, no spaces, not too long.
    host = urlparse(link).hostname or ""
    if len(link) > 500 or " " in link or "." not in host:
        raise ValueError("That link doesn't look right. Paste the full address, like mybusiness.com or instagram.com/yourshop.")
    return link


def site_name(link: str) -> str:
    """The site's name for the page: "instagram.com/yourshop" or "mybusiness.com"."""
    parsed = urlparse(link)
    host = (parsed.hostname or "").removeprefix("www.")
    path = parsed.path.strip("/")
    # The first part of the path helps on shared sites (instagram.com/shopname).
    return f"{host}/{path.split('/')[0]}" if path else host


async def read_link(link: str) -> dict:
    """
    What the business's page says: {"link", "site", "read", "title", "text"}.
    "read" is False when the page could not be opened or showed almost no
    text; the reason is logged, never shown to the page.
    """
    found = {"link": link, "site": site_name(link), "read": False, "title": "", "text": ""}
    try:
        # 1. Fetch it: public addresses only (every redirect is checked too).
        async with httpx.AsyncClient(
            timeout=LINK_SECONDS, follow_redirects=True, headers={"User-Agent": USER_AGENT},
            event_hooks={"request": [_only_public_requests]},
        ) as client:
            page = await fetch_page(link, client)
        # 2. Enough words to be about the business.
        text = (page.get("text") or "").strip()
        if len(text.split()) < MIN_PAGE_WORDS:
            logger.info(f"[business-link] {found['site']}: almost no text (likely needs a login)")
            return found
        found.update(read=True, title=(page.get("title") or "").strip()[:200], text=text[:LINK_TEXT_CHARS])
    except Exception as exc:
        logger.info(f"[business-link] {found['site']} could not be read: {exc!r}")
    return found


def link_notes(found: dict | None) -> str:
    """The link as notes for the analysis (added beside the person's own
    words, never saved as their goal). Empty when no link was given."""
    if not found:
        return ""
    # 1. Read: what the page says, marked as coming from their own page.
    if found["read"]:
        return (f"[From the business's own page, {found['site']}, read by Lavoo. Treat it as what the business "
                f"says about itself.]\nTitle: {found['title']}\n{found['text']}")
    # 2. Not read: say so, so nothing is guessed about it.
    return (f"[The business shared its page ({found['site']}), but it could not be opened (it may need a login). "
            f"Nothing is known from it: do not guess what it contains.]")


def based_on_line(found: dict | None = None, file_count: int = 0) -> str:
    """
    The line shown on the result, e.g.
    "Based on: what you told us, your page (mybusiness.com) and your 2 files."
    """
    # 1. What was used.
    parts = ["what you told us"]
    if found and found["read"]:
        parts.append(f"your page ({found['site']})")
    if file_count:
        parts.append(f"your {file_count} file{'s' if file_count != 1 else ''}")
    line = "Based on: " + (parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]) + "."
    # 2. A link that could not be opened is named, so nobody thinks it was used.
    if found and not found["read"]:
        line += f" We couldn't open {found['site']}, so it isn't included."
    return line
