"""Station-consensus credential reconciliation.

Credentials arrive from two stations (east gate and west gate).  The consensus
query answers "which circle does the narrow-edge box take" from the *latest
credential of each station*, so a station that records the same credential twice
still casts exactly one vote.  The reply also read-backs the number of supporting
stations and each part's share.

When the stationed credentials disagree the engine fails closed.  Either number
may be the stale or mis-recorded one, and a wrong dispatch stops the line and
forces rework, so the desk must reconcile late messages instead of receiving a
guess.  A single station that is the only one on file still answers: there is
nothing to reconcile against, and the share/majority fields say so explicitly.
"""

from .evidence import (WASH_TERMS, _text, cite, follow_up, latest_per_station,
                       model_mentions, station_filter, station_of, support)
from .index import View, build_view


def _agreed(shares):
    """The single part every stationed report agrees on, else None."""
    return next(iter(shares)) if len(shares) == 1 else None


def _tally(summary):
    return {"support": summary, "stations": summary["stations"], "shares": summary["shares"]}


def evaluate(query, records, policy, context):
    message = _text(query.get("text"), "维修问题", 600)
    view = records if isinstance(records, View) else build_view(records, policy, context.get("role", "viewer"))
    rows = view.rows
    options = model_mentions(message, policy, rows)
    if len(options) > 1:
        return {"items": [], "status": "choose_model", "choices": sorted(options)}
    model = next(iter(options), None)
    if model is None and "continue" in query:
        previous = query["continue"]
        if not isinstance(previous, dict):
            raise ValueError("会话凭据须为对象")
        model = _text(previous.get("model"), "会话型号", 40)
        if follow_up(model, rows, context)["snapshot"] != previous.get("snapshot"):
            return {"items": [], "status": "restart_conversation"}
    if model is None:
        return {"items": [], "status": "model_required"}

    station = station_filter(query)
    fits = [row for row in view.model_rows(model) if row["kind"] == "fit"]
    if station is not None:
        fits = [row for row in fits if station_of(row) == station]
    # Station-tagged credentials outrank a general catalog statement: when any
    # station has filed a position, the general row must not count as another
    # vote.  With no station data at all we fall back to the general records.
    stationed = [row for row in fits if station_of(row) is not None]
    positions = latest_per_station(stationed if stationed else fits)
    if positions is None or not positions:
        return {"items": [], "status": "insufficient_evidence"}
    summary = support(positions)
    part = _agreed(summary["shares"])
    if part is None:
        # Stations disagree.  Either circle can stop the line, so do not guess.
        return {**_tally(summary), "items": [], "status": "conflict",
                "continue": follow_up(model, rows, context)}

    citations = cite_positions(positions, part)
    if any(term in message for term in WASH_TERMS):
        washes = [row for row in view.model_rows(model)
                  if row["kind"] == "wash" and row["part"] == part]
        if station is not None:
            washes = [row for row in washes if station_of(row) == station]
        wash_positions = latest_per_station(washes)
        if wash_positions is None or not wash_positions:
            return {"items": [], "status": "insufficient_evidence"}
        citations.extend(cite_positions(wash_positions, part))
    return {**_tally(summary), "items": citations, "status": "supported", "part": part,
            "answer": " ".join(row["quote"] for row in citations),
            "continue": follow_up(model, rows, context)}


def cite_positions(positions, part):
    return [cite(row) for row in sorted(
        (row for row in positions.values() if row["part"] == part),
        key=lambda row: (station_of(row) is not None, station_of(row) or "", row["id"], row["edition"]))]
