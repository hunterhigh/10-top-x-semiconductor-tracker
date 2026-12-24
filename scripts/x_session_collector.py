"""Collect visible X timeline records with an explicitly supplied account session.

This deliberately uses X's public web UI and its rendered DOM. It does not
call undocumented GraphQL endpoints, rotate identities, or work around limits.
The caller owns persistence and only commits a snapshot after both timelines
finish without an authentication or navigation error.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone


class SessionCollectionError(RuntimeError):
    """The logged-in web session could not produce a complete timeline read."""


REPLYING_RE = re.compile(r"Replying to\s+@([A-Za-z0-9_]+)", re.IGNORECASE)
METRIC_RE = re.compile(
    r"(?P<count>[\d,.]+\s*[KMB]?)\s*(?P<kind>likes?|reposts?|retweets?|replies|views?)\b",
    re.IGNORECASE,
)


def _created_at(value: str) -> datetime | None:
    try:
        return datetime.strptime(value, "%a %b %d %H:%M:%S %z %Y").astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _parse_metrics(labels: list[str] | None) -> dict[str, int | None]:
    """Read engagement counts from English accessible labels; K/M/B are rounded."""
    result = {"like_count": None, "retweet_count": None, "reply_count": None, "view_count": None}
    aliases = {"like": "like_count", "repost": "retweet_count", "retweet": "retweet_count",
               "reply": "reply_count", "view": "view_count"}
    for label in labels or []:
        for match in METRIC_RE.finditer(label):
            kind = match.group("kind").casefold().rstrip("s")
            if kind == "replie":
                kind = "reply"
            metric = aliases.get(kind)
            if metric and result[metric] is None:
                token = re.sub(r"\s+", "", match.group("count")).upper()
                multiplier = 1
                if token[-1:] in {"K", "M", "B"}:
                    multiplier = {"K": 1_000, "M": 1_000_000, "B": 1_000_000_000}[token[-1]]
                    token = token[:-1]
                result[metric] = int(float(token.replace(",", "")) * multiplier)
    return result


def session_cookies(auth_token: str | None = None, ct0: str | None = None) -> list[dict]:
    """Build only the two X session cookies from environment/configured values."""
    auth_token = (auth_token if auth_token is not None else os.getenv("X_AUTH_TOKEN", "")).strip()
    ct0 = (ct0 if ct0 is not None else os.getenv("X_CT0", "")).strip()
    if not auth_token or not ct0:
        raise SessionCollectionError("X_AUTH_TOKEN and X_CT0 session secrets are required")
    return [
        {"name": "auth_token", "value": auth_token, "domain": ".x.com", "path": "/", "secure": True, "httpOnly": True},
        {"name": "ct0", "value": ct0, "domain": ".x.com", "path": "/", "secure": True, "httpOnly": False},
    ]


def normalize_article(article: dict, username: str, *, is_reply_tab: bool) -> dict | None:
    """Normalize one rendered article into the raw_tweets schema used downstream."""
    tweet_id = str(article.get("tweet_id") or "")
    if not tweet_id.isdigit():
        return None
    author = str(article.get("author_username") or "").lstrip("@").casefold()
    if author != username.casefold():
        return None
    text = article.get("text")
    created_at = article.get("created_at")
    if not isinstance(text, str) or not isinstance(created_at, str):
        return None
    try:
        parsed = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    replying_to = article.get("in_reply_to_username")
    if not replying_to and is_reply_tab:
        match = REPLYING_RE.search(str(article.get("context_text") or ""))
        replying_to = match.group(1) if match else None
    is_reply = bool(is_reply_tab and replying_to)
    kind = "post" if not is_reply else ("self_thread" if replying_to.casefold() == username.casefold() else "reply")
    metrics = _parse_metrics(article.get("metric_labels"))
    return {
        "tweet_id": tweet_id,
        "kind": kind,
        "url": f"https://x.com/{username}/status/{tweet_id}",
        "created_at": parsed.astimezone(timezone.utc).strftime("%a %b %d %H:%M:%S %z %Y"),
        "text": text,
        "lang": None,
        "like_count": metrics["like_count"],
        "retweet_count": metrics["retweet_count"],
        "reply_count": metrics["reply_count"],
        "quote_count": None,
        "view_count": metrics["view_count"],
        "bookmark_count": None,
        "conversation_id": None,
        "is_reply": is_reply,
        "in_reply_to_id": article.get("in_reply_to_id"),
        "in_reply_to_username": replying_to,
        "author_username": username,
        "is_retweet": False,
        "is_quote": False,
        "quoted_tweet_id": None,
        "retweeted_tweet_id": None,
        "entities": None,
        "cashtags": list(dict.fromkeys(match.upper() for match in re.findall(
            r"(?<![A-Za-z0-9_])\$([A-Za-z][A-Za-z0-9.-]{0,14})", text
        ))),
    }


def _article_records(page, username: str, is_reply_tab: bool) -> list[dict]:
    raw = page.locator('article[data-testid="tweet"]').evaluate_all("""nodes => nodes.map(article => {
      const status = [...article.querySelectorAll('a[href*="/status/"]')]
        .map(a => a.getAttribute('href')).find(h => h && /\\/status\\/\\d+/.test(h));
      const time = article.querySelector('time')?.getAttribute('datetime') || null;
      const text = article.querySelector('[data-testid="tweetText"]')?.innerText || '';
      const authorLink = [...article.querySelectorAll('a[href^="/"]')]
        .find(a => /^\\/[A-Za-z0-9_]+$/.test(a.getAttribute('href') || ''));
      const context = article.querySelector('[data-testid="socialContext"]')?.innerText || article.innerText.slice(0, 160);
      const metric_labels = [...article.querySelectorAll('button[aria-label]')]
        .map(button => button.getAttribute('aria-label')).filter(Boolean);
      return {tweet_id: status?.match(/\\/status\\/(\\d+)/)?.[1], created_at: time,
        text, author_username: authorLink?.getAttribute('href')?.slice(1), context_text: context, metric_labels};
    })""")
    return [row for value in raw if (row := normalize_article(value or {}, username, is_reply_tab=is_reply_tab))]


def _collect_timeline(page, username: str, *, is_reply_tab: bool, max_scrolls: int,
                      stop_ids: set[str], cutoff_iso: str | None) -> tuple[list[dict], bool]:
    url = f"https://x.com/{username}/with_replies" if is_reply_tab else f"https://x.com/{username}"
    response = page.goto(url, wait_until="domcontentloaded", timeout=45000)
    if response is not None and response.status >= 400:
        raise SessionCollectionError(f"X timeline returned HTTP {response.status}")
    try:
        page.locator('article[data-testid="tweet"]').first.wait_for(timeout=25000)
    except Exception as exc:
        body = page.locator("body").inner_text(timeout=5000).casefold()
        if any(term in body for term in ("log in", "sign in", "account access", "something went wrong")):
            raise SessionCollectionError("X session is logged out, challenged, or timeline is unavailable") from exc
        raise SessionCollectionError(f"X timeline did not render posts for @{username}") from exc

    collected: dict[str, dict] = {}
    crossed = False
    stagnant = 0
    cutoff = datetime.fromisoformat(cutoff_iso.replace("Z", "+00:00")) if cutoff_iso else None
    for _ in range(max_scrolls):
        before = len(collected)
        for tweet in _article_records(page, username, is_reply_tab):
            if tweet["tweet_id"] in stop_ids:
                crossed = True
                continue
            collected[tweet["tweet_id"]] = tweet
        if cutoff:
            old = [t for t in collected.values()
                   if (created := _created_at(t["created_at"])) is not None and created < cutoff]
            if old:
                crossed = True
        if crossed:
            break
        stagnant = stagnant + 1 if len(collected) == before else 0
        if stagnant >= 2:
            raise SessionCollectionError(f"timeline stopped advancing before reaching a known boundary for @{username}")
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(1200)
    else:
        if not crossed:
            raise SessionCollectionError(f"timeline scroll budget exhausted for @{username}")
    if not collected and not crossed:
        raise SessionCollectionError(f"timeline contained no usable posts for @{username}")
    return list(collected.values()), crossed


def collect_user(username: str, *, stop_ids: set[str] | None = None,
                 cutoff_iso: str | None = None, max_scrolls: int = 60) -> list[dict]:
    """Read posts and replies; fail unless each tab reaches its incremental boundary."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise SessionCollectionError("Playwright is required; install requirements.txt and Chromium") from exc
    cookies = session_cookies()
    stop_ids = stop_ids or set()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 900}, locale="en-US")
            context.add_cookies(cookies)
            page = context.new_page()
            try:
                posts, posts_crossed = _collect_timeline(page, username, is_reply_tab=False,
                                                          max_scrolls=max_scrolls, stop_ids=stop_ids,
                                                          cutoff_iso=cutoff_iso)
                replies, replies_crossed = _collect_timeline(page, username, is_reply_tab=True,
                                                              max_scrolls=max_scrolls, stop_ids=stop_ids,
                                                              cutoff_iso=cutoff_iso)
                if not posts_crossed or not replies_crossed:
                    raise SessionCollectionError(f"one or more timelines were incomplete for @{username}")
                merged = {tweet["tweet_id"]: tweet for tweet in posts + replies}
                return list(merged.values())
            finally:
                context.close()
                browser.close()
    except SessionCollectionError:
        raise
    except Exception as exc:
        raise SessionCollectionError(f"X browser session failed for @{username}: {exc}") from exc

