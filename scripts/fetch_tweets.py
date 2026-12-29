#!/usr/bin/env python3
"""Fetch posts and replies for one tracked X account using its web session.

The collector writes the established per-blogger raw_tweets.json schema. Both
posts and replies timelines must reach the saved time boundary before any local
files are updated, so failed or incomplete reads do not advance watermarks.
"""

import argparse
import json
import sys
from requests.exceptions import RequestException
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


# ----------------------------------------------------------------------------- config
DEFAULT_USER = "aleabitoreddit"

# Files live under data/bloggers/{blogger_id}/ so a mutable X handle never
# changes historical storage identity.
# incremental state and raw tweet store are fully isolated.
SCRIPT_DIR = Path(__file__).resolve().parent
DATA_DIR = SCRIPT_DIR.parent / "data"


def blogger_paths(blogger_id: str) -> tuple[Path, Path]:
    """Return (raw_tweets_path, state_path) for a stable blogger id."""
    d = DATA_DIR / "bloggers" / blogger_id
    return d / "raw_tweets.json", d / "state.json"


def blogger_profile_path(blogger_id: str) -> Path:
    return DATA_DIR / "bloggers" / blogger_id / "profile.json"

INCREMENTAL_OVERLAP_HOURS = 24

# ----------------------------------------------------------------------------- helpers
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')   # Windows console defaults to GBK, which can't print → etc.


def log(msg: str) -> None:
    print(msg, flush=True)


def load_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            log(f"WARNING: {path.name} was corrupt; ignoring it.")
    return default


def save_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)  # atomic-ish: never leave a half-written file


def _tweet_datetime(t: dict):
    """created_at like 'Mon Jun 01 02:52:08 +0000 2026' -> datetime, or None."""
    s = t.get("createdAt") or ""
    try:
        return datetime.strptime(s, "%a %b %d %H:%M:%S %z %Y")
    except ValueError:
        return None


def _tweet_date(t: dict):
    parsed = _tweet_datetime(t)
    return parsed.date() if parsed else None


def _parse_state_datetime(value):
    """Parse an ISO state timestamp as UTC, returning None for legacy/bad values."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _incremental_time_cutoff(state: dict):
    """Return the overlap-bounded incremental cutoff from the last good receipt."""
    last_success = (
        _parse_state_datetime(state.get("last_successful_fetch_utc"))
        or _parse_state_datetime(state.get("last_run_utc"))
    )
    if last_success is None:
        return None
    return last_success - timedelta(hours=INCREMENTAL_OVERLAP_HOURS)


def _numeric_tweet_id(value):
    text = str(value or "")
    return int(text) if text.isdigit() else None


def _newest_tweet_id(*values):
    candidates = [value for value in values if value]
    if not candidates:
        return None
    numeric_candidates = [
        (numeric, value)
        for value in candidates
        if (numeric := _numeric_tweet_id(value)) is not None
    ]
    if numeric_candidates:
        return max(numeric_candidates, key=lambda item: item[0])[1]
    return candidates[0]


def merge_tweet(previous, observed):
    """Preserve known metadata and full text when a web observation is partial."""
    merged = dict(previous)
    metrics = {"like_count", "retweet_count", "reply_count", "quote_count", "view_count", "bookmark_count"}
    for key, value in observed.items():
        if value is None or value == "" or value == [] or value == {}:
            continue
        if key == "text" and len(str(value)) < len(str(previous.get(key) or "")):
            continue
        if key == "conversation_id" and previous.get(key):
            continue
        if key in {"is_quote", "is_retweet"} and previous.get(key) is True and value is False:
            continue
        if key not in metrics and key in {"conversation_id", "in_reply_to_id", "quoted_tweet_id", "lang"} and previous.get(key) and not value:
            continue
        merged[key] = value
    return merged


# ----------------------------------------------------------------------------- main fetch
def fetch(username: str, backfill: bool, since_date=None, blogger_id: str | None = None, source="session") -> None:
    """Fetch one account through the X web session and atomically publish a complete snapshot."""
    from x_session_collector import SessionCollectionError, collect_user

    blogger_id = blogger_id or username
    raw_path, state_path = blogger_paths(blogger_id)
    profile_path = blogger_profile_path(blogger_id)
    state = load_json(state_path, {})
    profile = load_json(profile_path, {})
    existing = load_json(raw_path, [])
    if not isinstance(profile, dict) or not str(profile.get("id") or "").isdigit():
        log(f"FAILING: @{username} has no verified stable user id at {profile_path}")
        sys.exit(1)
    from x_identity import verify_handle
    try:
        if source == "public" and str(profile.get("user_name") or "").casefold() != username.casefold():
            from x_public_source import verify_profile_id
            verify_profile_id(username, profile.get("id"))
            renamed = True
        else:
            renamed = verify_handle(profile, username)
    except (ValueError, OSError) as exc:
        log(f"FAILING: cannot verify @{username} under blogger_id {blogger_id}: {exc}")
        sys.exit(1)
    if backfill and not since_date:
        log("FAILING: session-backed backfills must include --since-date to bound the web timeline")
        sys.exit(1)
    if str(state.get("username") or username).casefold() != username.casefold() and not renamed:
        log(f"FAILING: @{username} does not match the account stored under blogger_id {blogger_id}")
        sys.exit(1)

    known_ids = {str(row.get("tweet_id")) for row in existing if row.get("tweet_id")}
    newest = state.get("newest_tweet_id")
    if newest:
        known_ids.add(str(newest))

    # A time boundary applies to both the posts and replies tabs; an ID anchor
    # alone may be absent from one tab. Existing raw data supplies a safe first
    # boundary when state.json predates successful-fetch receipts.
    cutoff = None
    if backfill and since_date:
        cutoff = datetime.combine(since_date, datetime.min.time(), tzinfo=timezone.utc).isoformat()
    elif not backfill:
        cutoff_dt = _incremental_time_cutoff(state)
        if cutoff_dt is None:
            timestamps = [_parse_raw_timestamp(row.get("created_at")) for row in existing]
            timestamps = [value for value in timestamps if value]
            if timestamps:
                cutoff_dt = max(timestamps) - timedelta(hours=INCREMENTAL_OVERLAP_HOURS)
        cutoff = cutoff_dt.isoformat() if cutoff_dt else None

    try:
        if source == "public":
            from x_public_source import collect
            if not cutoff:
                raise ValueError("public collection requires an explicit time boundary")
            tweets, boundaries = collect(username, cutoff=datetime.fromisoformat(cutoff), max_pages=100)
            if set(boundaries) != {"posts", "/with_replies"} or any(
                value not in {"cutoff", "end"} for value in boundaries.values()
            ):
                raise ValueError(f"both public timelines must reach their boundary: {boundaries}")
        else:
            tweets = collect_user(username, stop_ids=known_ids if not cutoff else set(), cutoff_iso=cutoff)
    except (SessionCollectionError, ValueError, OSError, RequestException) as exc:
        log(f"FAILING: @{username} session collection incomplete; raw tweets and state watermark were left unchanged: {exc}")
        sys.exit(1)

    if source == "public" and cutoff:
        boundary = datetime.fromisoformat(cutoff)
        seen = {str(row.get("tweet_id")) for row in tweets}
        # The overlap protects against delayed publication. Older records are
        # already durable and may since have been deleted or become unavailable.
        # Only missing records in the new interval require live recovery.
        new_boundary = (
            _parse_state_datetime(state.get("last_successful_fetch_utc"))
            or _parse_state_datetime(state.get("last_run_utc"))
            or boundary
        )
        expected = {str(row["tweet_id"]) for row in existing if row.get("tweet_id") and not row.get("is_retweet")
                    and (created := _parse_raw_timestamp(row.get("created_at"))) is not None
                    and created > new_boundary}
        retained_overlap = sum(1 for row in existing if row.get("tweet_id")
            and str(row["tweet_id"]) not in seen and not row.get("is_retweet")
            and (created := _parse_raw_timestamp(row.get("created_at"))) is not None
            and boundary <= created <= new_boundary)
        from x_public_source import lookup_status
        for ident in sorted(expected - seen):
            try:
                recovered = lookup_status(username, ident)
                tweets.append(recovered)
                seen.add(ident)
            except (ValueError, OSError, RequestException) as exc:
                log(f"FAILING: @{username} cannot verify known status {ident}; watermark unchanged: {exc}")
                sys.exit(1)
        if expected - seen:
            log(f"FAILING: @{username} public timeline omitted {len(expected - seen)} known records; watermark unchanged: {','.join(sorted(expected - seen))}")
            sys.exit(1)
        if retained_overlap:
            log(f"@{username}: retained {retained_overlap} stored overlap records absent from the public timeline")

    filtered = []
    for tweet in tweets:
        created = _tweet_datetime({"createdAt": tweet.get("created_at")})
        if since_date and created and created.date() < since_date:
            continue
        if cutoff and created and created < datetime.fromisoformat(cutoff):
            continue
        filtered.append(tweet)
    by_id = {str(row["tweet_id"]): row for row in existing if row.get("tweet_id")}
    added = 0
    for tweet in filtered:
        tid = str(tweet["tweet_id"])
        # A partial page can start at an already-known continuation.
        root = by_id.get(tweet.get("conversation_id"))
        if root and root.get("conversation_id"):
            tweet["conversation_id"] = root["conversation_id"]
        if tid not in by_id:
            added += 1
        by_id[tid] = merge_tweet(by_id[tid], tweet) if tid in by_id else tweet
    merged = sorted(by_id.values(), key=lambda row: str(row.get("tweet_id") or ""), reverse=True)
    successful_at = datetime.now(timezone.utc).isoformat()
    state.update({
        "last_run_utc": successful_at,
        "last_successful_fetch_utc": successful_at,
        "last_source_tweets_seen": len(tweets),
        "last_timelines_read": 2,
        "last_new_tweets_added": added,
        "last_fetch_stop_reason": "time_boundary" if cutoff else "bounded_web_timeline",
        "username": username,
        "blogger_id": blogger_id,
        "source": "x_public_mirror" if source == "public" else "x_web_session",
    })
    if filtered:
        state["newest_tweet_id"] = _newest_tweet_id(
            state.get("newest_tweet_id"), *[row["tweet_id"] for row in filtered]
        )
    profile["observed_at"] = successful_at
    if renamed:
        profile["user_name"] = username
    save_json(raw_path, merged)
    save_json(profile_path, profile)
    save_json(state_path, state)
    log(f"Fetched @{username} via {source}: {len(tweets)} records seen, {added} added; total {len(merged)}")


def _parse_raw_timestamp(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.strptime(value, "%a %b %d %H:%M:%S %z %Y")
    except ValueError:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)
def main():
    ap = argparse.ArgumentParser(description="Fetch @user posts and replies from the X web timeline")
    ap.add_argument("--source", choices=("session", "public"), default="session")
    ap.add_argument("--user", default=DEFAULT_USER, help="screen name (no @)")
    ap.add_argument("--blogger-id", default="", help="stable storage/database id; defaults to --user")
    ap.add_argument("--backfill", action="store_true",
                    help="ignore saved state and pull a bounded history; use --since-date")
    ap.add_argument("--since-date", default="", metavar="YYYY-MM-DD",
                     help="stop paginating once tweets are older than this date "
                          "(bounds a --backfill pull instead of fetching the "
                          "account's ENTIRE history when only recent days are needed)")
    args = ap.parse_args()
    since_date = date.fromisoformat(args.since_date) if args.since_date else None
    fetch(args.user, args.backfill, since_date=since_date, blogger_id=args.blogger_id or args.user, source=args.source)


if __name__ == "__main__":
    main()
