#!/usr/bin/env python3
"""Resolve unverified US cashtags against the Nasdaq Trader symbol directory.

Both directory files are read once per run and never stored. A mapping needs
one exact symbol, no test issue, ETF or derivative security, and a company name
that agrees with the hint from the source post. Everything else stays in
ticker_review.json with a reason in the audit file. The file keeps its old name
because skill/SKILL.md documents this command; EODHD is no longer called.
"""

import argparse
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import requests


SCRIPT_DIR = Path(__file__).resolve().parent
DATA_DIR = SCRIPT_DIR.parent / "data"
REVIEW_PATH = DATA_DIR / "ticker_review.json"
TMAP_PATH = DATA_DIR / "ticker_map.json"
AUDIT_PATH = DATA_DIR / "ticker_resolution_eodhd.json"
DIRECTORY_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/{name}"
DIRECTORY_FILES = {"nasdaqlisted.txt": "Symbol", "otherlisted.txt": "ACT Symbol"}
SHARE_CLASS_RE = re.compile(
    r"\s+(?:-\s+)?(?:(?:Class|Series) [A-Z]\b|Common (?:Stock|Shares?|Units?)|Ordinary Shares?|"
    r"American Depositary|Depositary|Capital Stock|Subordinate Voting|Registered Shares?|New York Registry).*$", re.I)
NOT_EQUITY_RE = re.compile(
    r"\b(?:warrants?|rights?|units?|preferred|preference|notes?|debentures?|bonds?|fund|etn)\b|%", re.I)
US_SYMBOL_RE = re.compile(r"^[A-Z]{1,5}(?:[.-][A-Z])?$")
COMPANY_SUFFIXES = {
    "inc", "incorporated", "corp", "corporation", "company", "co", "ltd",
    "limited", "plc", "holdings", "holding", "group", "sa", "nv",
}


def load_json(path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"Invalid JSON in {path}: {exc}") from exc


def save_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def name_tokens(value):
    tokens = re.findall(r"[a-z0-9]+", (value or "").lower())
    return [token for token in tokens if token not in COMPANY_SUFFIXES]


def company_names_match(hint, provider_name):
    hint_tokens = name_tokens(hint)
    provider_tokens = name_tokens(provider_name)
    if not hint_tokens or not provider_tokens:
        return False
    hint_text = "".join(hint_tokens)
    provider_text = "".join(provider_tokens)
    provider_initials = "".join(token[0] for token in provider_tokens)
    return (
        hint_text == provider_text
        or hint_text in provider_text
        or provider_text in hint_text
        or (len(hint_tokens) == 1 and hint_text == provider_initials)
    )


def has_verified_mapping(symbol, ticker_map):
    entry = ticker_map.get(symbol)
    if isinstance(entry, dict) and all(
        (entry.get("verified"), entry.get("exchange"), entry.get("currency"), entry.get("price_symbol"))
    ):
        return True
    raw_confirmed = ticker_map.get("_us_confirmed") or []
    confirmed = raw_confirmed if isinstance(raw_confirmed, list) else str(raw_confirmed).split()
    return symbol in confirmed


def parse_directory(text, symbol_column):
    """Read one pipe-delimited file; a missing trailer means a cut-off download."""
    lines = text.splitlines()
    if len(lines) < 3 or not lines[-1].startswith("File Creation Time"):
        raise ValueError("incomplete symbol directory")
    header = lines[0].split("|")
    if not {symbol_column, "Security Name", "ETF", "Test Issue"} <= set(header):
        raise ValueError("unexpected symbol directory columns")
    rows = [dict(zip(header, line.split("|"))) for line in lines[1:-1]]
    return [{"symbol": row[symbol_column], "name": row["Security Name"],
             "etf": row["ETF"] == "Y", "test": row["Test Issue"] == "Y"} for row in rows]


def load_directory(request_get=requests.get):
    """Return every listing by exact symbol, from both files or not at all."""
    listings = {}
    for name, column in DIRECTORY_FILES.items():
        response = request_get(DIRECTORY_URL.format(name=name), timeout=30)
        response.raise_for_status()
        for row in parse_directory(response.text, column):
            listings.setdefault(row["symbol"], []).append(row)
    return listings


def issuer_name(security_name):
    return SHARE_CLASS_RE.sub("", security_name).strip()


def names_agree(hint, security_name):
    """company_names_match, minus substrings inside a word and bare initials."""
    issuer = issuer_name(security_name)
    left, right = ([t for t in name_tokens(value) if t != "the"] for value in (hint, issuer))
    size = min(len(left), len(right))
    return company_names_match(hint, issuer) and size > 0 and (
        left[:size] == right[:size] or "".join(left) == "".join(right))


def select_us_equity(symbol, company_hint, listings):
    rows = listings.get(symbol, [])
    if not rows:
        return None, "not_in_us_symbol_directory"
    if len(rows) != 1:
        return None, "ambiguous_us_symbol"
    row = rows[0]
    if row["test"]:
        return None, "test_issue"
    if row["etf"]:
        return None, "etf_not_auto_resolved"
    if NOT_EQUITY_RE.search(row["name"]):
        return None, "not_common_equity"
    if not names_agree(company_hint, row["name"]):
        return None, "company_name_mismatch"
    return row, None


def safe_provider_error(exc):
    """Report only exception class and HTTP status, never the request URL."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    kind = type(exc).__name__
    return f"provider_error:{kind}:HTTP {status}" if isinstance(status, int) else f"provider_error:{kind}"


def registry_entry(symbol, company):
    return {
        "instrument_id": f"US:{symbol}",
        "company": company,
        "exchange": "US",
        "market": "US",
        "country": "USA",
        "currency": "USD",
        "price_symbol": symbol,
        "verified": True,
        "verification_source": "Nasdaq Trader Symbol Directory",
        "isin": None,
    }


def resolve(review, ticker_map, listings):
    resolved = {}
    audit_rows = []
    for item in review.get("unverified") or review.get("unmapped") or []:
        symbol = str(item.get("symbol") or "")
        hint = item.get("company_name_hint")
        known = ticker_map.get(symbol)
        reviewed = isinstance(known, dict) and known.get("verification_status") == "manual_reviewed_unresolved"
        if not US_SYMBOL_RE.fullmatch(symbol) or not hint or reviewed or has_verified_mapping(symbol, ticker_map):
            continue
        match, reason = select_us_equity(symbol, hint, listings)
        if match:
            resolved[symbol] = registry_entry(symbol, hint)
        audit_rows.append({
            "symbol": symbol,
            "company_name_hint": hint,
            "status": "verified" if match else "needs_review",
            "reason": reason,
        })
    return resolved, sorted(audit_rows, key=lambda row: row["symbol"])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="write verified identities into data/ticker_map.json")
    args = parser.parse_args()

    try:
        listings = load_directory()
    except (requests.RequestException, ValueError) as exc:
        print(f"US symbol directory unavailable, keeping existing mappings: {safe_provider_error(exc)}")
        return 0

    ticker_map = load_json(TMAP_PATH, {})
    resolved, rows = resolve(load_json(REVIEW_PATH, {}), ticker_map, listings)
    # An unchanged queue must not add a new audit version every three hours.
    if load_json(AUDIT_PATH, {}).get("results") != rows:
        save_json(AUDIT_PATH, {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "applied": bool(args.apply),
            "resolved_count": len(resolved),
            "results": rows,
        })
    if args.apply and resolved:
        ticker_map.update(resolved)
        save_json(TMAP_PATH, ticker_map)
    print(f"US symbol directory: {len(resolved)} verified, {len(rows) - len(resolved)} need review")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
