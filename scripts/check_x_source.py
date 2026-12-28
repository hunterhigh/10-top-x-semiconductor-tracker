#!/usr/bin/env python3
"""Run the X collector locally without changing repository data."""
import argparse
import json
from datetime import datetime, timedelta, timezone

from roster import load_bloggers
from x_session_collector import SessionCollectionError, collect_user


def validate_records(username, rows, cutoff, now):
    """Check the live result against the raw tweet contract before reporting success."""
    required = {"tweet_id", "kind", "url", "created_at", "text", "author_username", "is_reply",
                "in_reply_to_username", "in_reply_to_id", "lang", "like_count", "retweet_count",
                "reply_count", "quote_count", "view_count", "bookmark_count", "conversation_id",
                "is_retweet", "is_quote", "quoted_tweet_id", "retweeted_tweet_id", "entities", "cashtags"}
    errors, seen = [], set()
    for row in rows:
        if not isinstance(row, dict) or required - row.keys():
            errors.append("missing required fields")
            continue
        ident = str(row["tweet_id"])
        if not ident.isdigit() or ident in seen:
            errors.append("invalid or duplicate ID")
        seen.add(ident)
        if str(row["author_username"]).casefold() != username.casefold():
            errors.append("author mismatch")
        if row["url"] != f"https://x.com/{username}/status/{ident}":
            errors.append("URL mismatch")
        if not isinstance(row["text"], str) or (not row["text"].strip() and not row.get("media_urls") and not row.get("quoted_tweet_id")):
            errors.append("empty text")
        try:
            created = datetime.strptime(row["created_at"], "%a %b %d %H:%M:%S %z %Y")
            if not cutoff <= created <= now + timedelta(minutes=5):
                errors.append("timestamp outside requested window")
        except (ValueError, TypeError):
            errors.append("invalid timestamp")
        kind = row["kind"]
        if kind not in {"post", "reply", "self_thread"} or bool(row["is_reply"]) != (kind != "post"):
            errors.append("inconsistent reply kind")
        if kind != "post" and not row["in_reply_to_username"]:
            errors.append("missing reply context")
        if not isinstance(row["cashtags"], list):
            errors.append("invalid cashtags")
    if not rows:
        errors.append("no live records")
    return sorted(set(errors))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user", help="test one handle; default is every active account")
    parser.add_argument("--days", type=int, default=1, help="lookback window in UTC days")
    args = parser.parse_args()
    if args.days < 1:
        parser.error("--days must be positive")
    accounts = load_bloggers()
    if args.user:
        accounts = [a for a in accounts if a["username"].casefold() == args.user.lstrip("@").casefold()]
        if not accounts:
            parser.error("handle is not in the active roster")
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=args.days)
    failed = 0
    for account in accounts:
        try:
            rows = collect_user(account["username"], cutoff_iso=cutoff.isoformat())
            rows = [r for r in rows if _in_window(r, cutoff)]
            errors = validate_records(account["username"], rows, cutoff, now)
            failed += bool(errors)
            print(json.dumps({"username": account["username"], "status": "failed" if errors else "ok",
                              "records": len(rows), "errors": errors}, ensure_ascii=False), flush=True)
        except SessionCollectionError as exc:
            failed += 1
            print(json.dumps({"username": account["username"], "status": "failed", "reason": str(exc)}, ensure_ascii=False), flush=True)
    return int(bool(failed))


def _in_window(row, cutoff):
    try:
        return datetime.strptime(row.get("created_at", ""), "%a %b %d %H:%M:%S %z %Y") >= cutoff
    except (TypeError, ValueError):
        return True  # Let the contract validator report malformed timestamps.


if __name__ == "__main__":
    raise SystemExit(main())
