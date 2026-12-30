"""Account-local raw tweets, newest ID first. Migrate with this script or roll back with --reverse."""
import argparse
import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory


def raw_timestamp(value):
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


def _store(account: Path) -> Path:
    legacy = account / "raw_tweets.json"
    monthly = account / "raw_tweets"
    if legacy.exists():
        if monthly.exists():
            raise ValueError(f"{account}: both raw tweet layouts exist, incomplete migration")
        return legacy
    return monthly


def has_raw(account: Path) -> bool:
    store = _store(account)
    return store.is_file() or any(store.glob("*.json"))


def _ordered(rows: list[dict]) -> list[dict]:
    seen = set()
    for row in rows:
        key = str(row["tweet_id"])
        if key in seen:
            raise ValueError(f"Duplicate tweet_id {key}")
        seen.add(key)
    return sorted(rows, key=lambda row: int(row["tweet_id"]), reverse=True)


def read_raw(account: Path) -> list[dict]:
    store = _store(account)
    files = [store] if store.is_file() else store.glob("*.json")
    rows = []
    for path in files:
        rows.extend(json.loads(path.read_bytes()))
    return _ordered(rows)


def _save(path: Path, rows: list[dict]) -> None:
    content = json.dumps(rows, ensure_ascii=False, indent=2).encode()
    if path.is_file() and path.read_bytes() == content:
        return
    tmp = path.with_suffix(".json.tmp")
    tmp.write_bytes(content)
    tmp.replace(path)


def write_raw(account: Path, rows: list[dict]) -> None:
    """Replace the complete account history, changing only affected month files."""
    store = _store(account)
    if store.is_file():
        raise ValueError(f"{account}: migrate legacy files with python scripts/raw_tweets.py before syncing")
    groups = defaultdict(list)
    for row in _ordered(rows):
        timestamp = raw_timestamp(row.get("created_at") or row.get("createdAt"))
        month = timestamp.strftime("%Y-%m") if timestamp else "unknown"
        groups[month].append(row)
    if not groups:
        groups["unknown"] = []  # Git cannot track an empty directory.
    store.mkdir(parents=True, exist_ok=True)
    for month, batch in groups.items():
        _save(store / f"{month}.json", batch)
    for path in store.glob("*.json"):
        if path.stem not in groups:
            path.unlink()


def migrate(root: Path, *, reverse: bool = False) -> None:
    """Stage and verify every account before retiring any source files."""
    with TemporaryDirectory(dir=root.parent) as tmp:
        changes = []
        for account in sorted(root.iterdir()):
            if not account.is_dir():
                continue
            source = _store(account)
            if not source.exists() or source.is_file() == reverse:
                continue
            rows = read_raw(account)
            stage = Path(tmp) / account.name
            stage.mkdir()
            if reverse:
                _save(stage / "raw_tweets.json", rows)
            else:
                write_raw(stage, rows)
            if read_raw(stage) != rows:
                raise ValueError(f"{account}: migration changed raw tweets")
            changes.append((source, _store(stage)))
            print(f"{account.name}: {len(rows)} tweets verified")
        for source, staged in changes:
            staged.rename(source.parent / staged.name)
            source.rename(staged.parent / source.name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reverse", action="store_true", help="merge monthly files back to the old layout")
    options = parser.parse_args()
    migrate(Path(__file__).resolve().parents[1] / "data" / "bloggers", reverse=options.reverse)
