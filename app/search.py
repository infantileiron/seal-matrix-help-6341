"""Single-flight, snapshot-pinned search.

A search must see one publication version from start to finish, even if a
publish, ingest or withdrawal commits while the request is running.  We achieve
that by copying the published identity and records out of one read transaction
and then doing all evaluation against that immutable copy.

Compiling the index (authorization views, per-model lists) is expensive for tens
of thousands of credentials, so it is done once per
(generation, revision, checksum) and shared.  Concurrent misses for the same
snapshot collapse into a single build; other snapshots proceed independently so
a slow first build cannot serialize live traffic.
"""

from threading import Condition

from app.domain.contracts import DEMOS
from app.domain.engine import evaluate
from app.domain.index import CatalogIndex, build_view
from app.errors import BusinessError, Missing
from app.jsoncodec import dump, object_value
from app.policies import get
from app.releases import active, checked_snapshot

MAX_INDEXED = 2


class Snapshot:
    __slots__ = ("generation", "revision", "checksum", "records", "policy", "index")

    def __init__(self, generation, revision, checksum, records, policy):
        self.generation = generation
        self.revision = revision
        self.checksum = checksum
        self.records = records
        self.policy = policy
        self.index = CatalogIndex(records, policy)

    def view(self, role):
        return self.index.view(role)


def _key(release):
    return (release["generation"], release["revision"], release["checksum"])


class SnapshotCache:
    def __init__(self, maximum=MAX_INDEXED):
        self.maximum = maximum
        self._entries = {}
        self._order = []
        self._building = set()
        self._condition = Condition()

    def get(self, key, load):
        with self._condition:
            entry = self._entries.get(key)
            if entry is not None:
                self._touch(key)
                return entry
            while key in self._building:
                self._condition.wait()
                entry = self._entries.get(key)
                if entry is not None:
                    return entry
            self._building.add(key)
        try:
            snapshot = load()
        except BaseException:
            with self._condition:
                self._building.discard(key)
                self._condition.notify_all()
            # Surface the original Conflict/BusinessError to every requester.
            raise
        with self._condition:
            self._building.discard(key)
            self._store(key, snapshot)
            self._condition.notify_all()
        return snapshot

    def _store(self, key, snapshot):
        self._entries[key] = snapshot
        self._touch(key)
        while len(self._entries) > self.maximum:
            oldest = next(candidate for candidate in self._order if candidate in self._entries)
            self._entries.pop(oldest, None)
            self._order.remove(oldest)

    def _touch(self, key):
        if key in self._order:
            self._order.remove(key)
        self._order.append(key)

    def clear(self):
        with self._condition:
            self._entries.clear()
            self._order.clear()
            self._condition.notify_all()


def live_search(db, cache, query, actor):
    query = object_value(query, "query")
    current = active(db)
    if current is None:
        raise Missing("Publish a catalog before searching")
    key = _key(current)

    def load():
        # Runs inside this request's read transaction: identity, records and
        # policy all belong to the same publication version.
        records = [body for _, _, body in checked_snapshot(db, current)]
        return Snapshot(current["generation"], current["revision"], current["checksum"],
                        records, get(db, current["revision"]))

    snapshot = cache.get(key, load)
    context = {"actor": actor.name, "role": actor.role,
               "revision": snapshot.revision, "generation": snapshot.generation}
    if "minute" in query:
        context["minute"] = query["minute"]
    return execute_snapshot(snapshot, query, context)


def execute_snapshot(snapshot, query, context):
    query = object_value(query, "query")
    if sum(len(str(key)) for key in query) > 1500 or len(dump(query).encode("utf-8")) > 16000:
        raise BusinessError("Query exceeds its size limit")
    try:
        result = object_value(evaluate(query, snapshot.view(context["role"]), snapshot.policy, context), "result")
        items = result.get("items")
        if not isinstance(items, list) or any(not isinstance(item, dict) or
             not isinstance(item.get("id"), str) or not item["id"] for item in items):
            raise BusinessError("Invalid item list returned by search")
        dump(result)
    except (ValueError, TypeError, KeyError, OverflowError) as error:
        raise BusinessError(str(error)[:300]) from error
    return {**result, "generation": snapshot.generation, "revision": snapshot.revision,
            "snapshot": snapshot.checksum}


def execute(query, rows, policy, context):
    """Evaluate against an explicit record list (preview / operation checks)."""
    view = rows if hasattr(rows, "model_rows") else build_view(rows, policy, context.get("role", "viewer"))
    try:
        return object_value(evaluate(query, view, policy, context), "result")
    except (ValueError, TypeError, KeyError, OverflowError) as error:
        raise BusinessError(str(error)[:300]) from error


def validate_examples(rows, policy, actor, examples=None, current=None):
    current = current or {"revision": 0, "generation": 0}
    cases = examples if examples is not None else DEMOS
    if not isinstance(cases, (list, tuple)) or not 1 <= len(cases) <= 100:
        raise BusinessError("Supply 1–100 query examples")
    output = []
    for case in cases:
        if not isinstance(case, (list, tuple)) or len(case) != 2:
            raise BusinessError("Each example is [query, expected_top_id]")
        query, expected = case
        query = object_value(query, "example query")
        if expected is not None and not isinstance(expected, str):
            raise BusinessError("Expected item ID must be a string or null")
        result = execute(query, rows, policy, context_for(actor, current, query))
        actual = result["items"][0]["id"] if result["items"] else None
        output.append({"expected": expected, "actual": actual, "pass": actual == expected})
    return {"matched": sum(row["pass"] for row in output), "total": len(output), "cases": output}


def context_for(actor, current, query):
    context = {"actor": actor.name, "role": actor.role,
               "revision": current["revision"], "generation": current["generation"]}
    if "minute" in query:
        context["minute"] = query["minute"]
    return context
