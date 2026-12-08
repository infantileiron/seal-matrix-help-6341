"""Domain helpers for model resolution, station consensus and evidence citation."""

import re
import unicodedata
from collections import defaultdict

from app.jsoncodec import digest

from .index import build_view

STATION_FIELDS = ("station", "site")
WASH_TERMS = ("洗", "签收", "交接", "clearance")


def _text(value, name, maximum):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f"{name} must have 1–{maximum} characters")
    return value.strip()


def model_mentions(message, policy, rows):
    normalized = unicodedata.normalize("NFKC", message).casefold()
    aliases = policy.get("aliases", {}) if isinstance(policy, dict) else {}
    if not isinstance(aliases, dict):
        aliases = {}
    direct = {token.upper() for token in re.findall(r"(?<![a-z0-9])c[0-9]+(?![a-z0-9])", normalized)}
    known = {row["model"] for row in rows}
    matches = {value for alias, value in aliases.items()
               if isinstance(alias, str) and isinstance(value, str)
               and alias.casefold() in normalized and value in known}
    return direct | matches


def authorized_records(records, policy, role):
    return build_view(records, policy, role).rows


def search_token(model, rows, context):
    proof = [[row["id"], row["edition"], row["part"], row["text"]]
             for row in sorted(rows, key=lambda row: row["id"]) if row["model"] == model]
    return digest([model, context.get("actor"), context.get("role"), context.get("revision"), proof])


def station_of(row):
    for field in STATION_FIELDS:
        value = row.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def cite(row):
    return {"id": row["id"], "kind": row["kind"], "edition": row["edition"],
            "quote": row["text"], "station": station_of(row)}


def latest_per_station(rows):
    """One current position per station.

    Re-submitting the same credential, or retrying with a newer edition in the
    same station, never adds a vote: only the latest edition of each station
    counts.  Returns None when a station's latest edition names two parts, which
    is a recording error that must not be counted as consensus.
    """
    grouped = defaultdict(list)
    for row in rows:
        grouped[station_of(row)].append(row)
    positions = {}
    for station, candidates in grouped.items():
        newest = max(row["edition"] for row in candidates)
        current = [row for row in candidates if row["edition"] == newest]
        if len({row["part"] for row in current}) != 1:
            return None
        positions[station] = max(current, key=lambda row: (row["edition"], row["id"]))
    return positions


def support(positions):
    stations = len(positions)
    counts = defaultdict(int)
    for row in positions.values():
        counts[row["part"]] += 1
    shares = {part: round(count / stations, 6) for part, count in sorted(counts.items())}
    sources = [{"station": station, "part": row["part"], "edition": row["edition"], "id": row["id"]}
               for station, row in sorted(positions.items(),
                                          key=lambda pair: (pair[0] is not None, pair[0] or ""))]
    return {"stations": stations, "shares": shares, "sources": sources}


def station_filter(query):
    for field in STATION_FIELDS:
        value = query.get(field)
        if value is not None:
            return _text(value, "站点名称", 80)
    return None


def follow_up(model, rows, context):
    return {"model": model, "snapshot": search_token(model, rows, context)}
