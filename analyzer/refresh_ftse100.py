"""Refresh the FTSE 100 snapshot used by the analyzer."""
import json
import re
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


def save_snapshot(members, path=SNAPSHOT):
    if path.exists() and json.loads(path.read_text(encoding="utf-8"))["members"] == members:
        return
    snapshot = {"source": SOURCE, "updated": datetime.now(timezone.utc).date().isoformat(),
                "members": members}
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


if __name__ == "__main__":
    request = Request(SOURCE, headers={"User-Agent": "Foxorox index membership updater"})
    with urlopen(request, timeout=30) as response:
        save_snapshot(constituents(json.load(response)))
