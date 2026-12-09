"""Refresh the FTSE 100 snapshot used by the analyzer."""
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen

SOURCE = "https://apidata.londonstockexchange.com/instrument-summaries/v1?indexCode=UKX"
SNAPSHOT = Path(__file__).with_name("ftse100.json")


def constituents(payload):
    rows = payload["Data"]
    if payload.get("statusCode") != 200 or len(rows) != 100:
        raise ValueError("Expected the complete UKX response with 100 constituents")
    members = []
    for row in rows:
        code = row["tidm"].strip()
        name = row["issuerName"].strip()
        if not name or not re.fullmatch(r"[A-Z0-9]+(?:\.[A-Z0-9]*)?", code):
            raise ValueError(f"Invalid constituent: {code!r}")
        ticker = code.rstrip(".").replace(".", "-") + ".L"
        members.append({"code": code, "symbol": ticker, "name": name})
    if len({member["symbol"] for member in members}) != 100:
        raise ValueError("Duplicate UKX symbols")
    return sorted(members, key=lambda member: member["code"])


CACHE = Path(tempfile.gettempdir()) / "foxorox-ftse100-cache.json"


def as_pairs(members):
    return tuple((member["symbol"], member["name"]) for member in members)


def latest_members():
    bundled = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    try:
        cached = json.loads(CACHE.read_text(encoding="utf-8"))
        if cached["updated"] >= bundled["updated"] and len(cached["members"]) == 100:
            pairs = as_pairs(cached["members"])
            if len({symbol for symbol, _ in pairs}) == 100:
                return pairs
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return as_pairs(bundled["members"])


def save_snapshot(members, path):
    snapshot = {"source": SOURCE, "updated": datetime.now(timezone.utc).date().isoformat(),
                "members": members}
    temporary = path.with_suffix(f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def refresh_members():
    request = Request(SOURCE, headers={"User-Agent": "Foxorox index membership updater"})
    with urlopen(request, timeout=30) as response:
        members = constituents(json.load(response))
    save_snapshot(members, CACHE)
    return as_pairs(members)
