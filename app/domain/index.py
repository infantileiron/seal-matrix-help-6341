"""Immutable, read-only views over one published catalog snapshot.

Snapshots are large (tens of thousands of credentials) and are read by many
concurrent queries.  Loading and parsing them per request would dominate latency
and memory, so a published snapshot is compiled once and shared.  Everything in
this module is immutable after construction.  Role views hold references to the
same row dictionaries; only the (small) per-role row lists are duplicated.

Authorization is part of the view because the policy decides which scopes a
role may read.  A view therefore belongs to one (records, policy, role) triple.
"""

from collections import defaultdict
from threading import Lock

# Roles defined by app.access; kept local so the domain stays independent of
# the HTTP layer.  Unknown roles simply become an empty, fail-closed view.
ROLES = ("viewer", "editor", "publisher")

SEARCHABLE_KINDS = frozenset({"fit", "wash"})


def searchable(row):
    if row.get("withdrawn") is True:
        return False
    values = [row.get(field) for field in ("model", "part", "text")]
    return (row.get("kind") in SEARCHABLE_KINDS
            and all(isinstance(value, str) and value.strip() for value in values)
            and type(row.get("edition")) is int and row["edition"] > 0)


def build_views(valid, policy):
    """Build every role view in one pass over the records.

    A record's scope is looked up once; the same record object is then shared
    by all role views that are allowed to see it.
    """
    allowed_by_role = {role: frozenset(
        scope for scope in _scopes_for(policy, role) if isinstance(scope, str))
        for role in ROLES}
    grouped = {role: defaultdict(list) for role in ROLES}
    for row in valid:
        scope = row.get("scope")
        for role, allowed in allowed_by_role.items():
            if scope in allowed:
                model = row.get("model")
                if isinstance(model, str) and model:
                    grouped[role][model].append(row)
    return {role: View.from_grouped(grouped[role]) for role in ROLES}


class View:
    __slots__ = ("rows", "by_model")

    def __init__(self, rows):
        self.rows = tuple(rows)
        grouped = defaultdict(list)
        for row in self.rows:
            model = row.get("model")
            if isinstance(model, str) and model:
                grouped[model].append(row)
        self.by_model = {model: tuple(items) for model, items in grouped.items()}

    @classmethod
    def from_grouped(cls, grouped):
        view = cls.__new__(cls)
        view.by_model = {model: tuple(items) for model, items in grouped.items()}
        view.rows = tuple(row for items in view.by_model.values() for row in items)
        return view

    def model_rows(self, model):
        return self.by_model.get(model, ())


def _scopes_for(policy, role):
    scopes_for = policy.get("scopes", {}) if isinstance(policy, dict) else {}
    if not isinstance(scopes_for, dict):
        return ()
    scopes = scopes_for.get(role, ())
    return scopes if isinstance(scopes, list) else ()


def build_view(records, policy, role):
    scopes = _scopes_for(policy, role)
    # scopes must be hashable before the membership test; anything else fails closed.
    allowed = frozenset(scope for scope in scopes if isinstance(scope, str))
    return View([row for row in records
                 if searchable(row) and row.get("scope") in allowed])


class CatalogIndex:
    """One published snapshot compiled once per policy revision."""

    __slots__ = ("records", "valid", "policy", "_views", "_lock")

    def __init__(self, records, policy):
        self.records = records
        self.valid = [row for row in records if searchable(row)]
        self.policy = policy
        self._views = build_views(self.valid, policy)
        self._lock = Lock()

    def view(self, role):
        view = self._views.get(role)
        if view is not None:
            return view
        with self._lock:
            view = self._views.get(role)
            if view is None:
                # Unknown roles never gain privileges: an empty view fails closed.
                view = self._views[role] = View([])
            return view
