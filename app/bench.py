"""Reproduce the capacity targets without an external benchmark harness.

Builds a synthetic catalog with twelve thousand credentials, publishes it, then
fires 48 simultaneous queries through the real HTTP server and reports the 95th
percentile latency and peak RSS.

    python3 -m app bench --count 12000 --concurrency 48

The script builds its own temporary database and removes it afterwards, so it
never touches CATALOG_DB.
"""

from __future__ import annotations

import http.client
import json
import resource
import sys
import tempfile
import threading
import time
from pathlib import Path

from app.access import Actor
from app.domain.contracts import POLICY
from app.http_api import create_server
from app.jsoncodec import dump
from app.service import CatalogService

VIEW_TOKEN = "bench-viewer-token-at-least-24-chars"
EDIT_TOKEN = "bench-editor-token-at-least-24-chars"
PUBLISH_TOKEN = "bench-publisher-token-at-least-24-chars"


def _records(count):
    for index in range(count):
        model = f"M{index:05d}"
        yield {"id": f"FIT-{index:05d}", "kind": "fit", "model": model,
               "part": f"P{index % 17:02d}", "edition": 1 + index % 3,
               "scope": "public", "station": f"站{index % 48:02d}",
               "text": f"{model} 餐盒使用 {index % 17} 号密封圈。"}


def _build(path, count):
    service = CatalogService(path)
    editor = Actor("bench-editor", "editor")
    publisher = Actor("bench-publisher", "publisher")
    service.seed()
    records = list(_records(count))
    for start in range(0, len(records), 2000):
        service.edit(editor, "ingest", {"events": [
            {"id": row["id"], "sequence": 1, "record": row} for row in records[start:start + 2000]
        ]}, f"bench-ingest-{start}")
    staged = service.edit(publisher, "stage", {"policy": POLICY}, "bench-policy")
    current = service.status()["generation"]
    service.edit(publisher, "publish", {"revision": staged["revision"], "expected_generation": current},
                 "bench-publish")
    return service


def _percentile(values, fraction):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(fraction * len(ordered)) - 1)]


def run(count=12000, concurrency=48):
    folder = tempfile.TemporaryDirectory(prefix="catalog-bench-")
    try:
        database = Path(folder.name) / "catalog.sqlite3"
        service = _build(database, count)
        actors = {VIEW_TOKEN: Actor("bench-viewer", "viewer"),
                  EDIT_TOKEN: Actor("bench-editor", "editor"),
                  PUBLISH_TOKEN: Actor("bench-publisher", "publisher")}
        server = create_server(("127.0.0.1", 0), service, actors)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        port = server.server_port
        queries = [{"query": {"text": f"M{(index * 251) % count:05d} 装哪个密封圈"}}
                   for index in range(concurrency)]
        gate = threading.Barrier(concurrency)
        timings, statuses = [], []

        def ask(index):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                gate.wait(timeout=10)
                started = time.perf_counter()
                connection.request("POST", "/v1/search", json.dumps(queries[index]),
                                   {"Authorization": f"Bearer {VIEW_TOKEN}",
                                    "Content-Type": "application/json"})
                response = connection.getresponse()
                response.read()
                timings.append(time.perf_counter() - started)
                statuses.append(response.status)
            finally:
                connection.close()

        warmup = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            warmup.request("POST", "/v1/search", json.dumps(queries[0]),
                           {"Authorization": f"Bearer {VIEW_TOKEN}", "Content-Type": "application/json"})
            warmup.getresponse().read()
        finally:
            warmup.close()
        workers = [threading.Thread(target=ask, args=(index,)) for index in range(concurrency)]
        wall = time.perf_counter()
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        wall = time.perf_counter() - wall
        server.shutdown()
        server.server_close()
        thread.join(2)
        failures = [status for status in statuses if status != 200]
        return {"records": count, "concurrency": concurrency,
                "p95_ms": round(_percentile(timings, 0.95) * 1000, 2),
                "max_ms": round(max(timings) * 1000, 2),
                "wall_ms": round(wall * 1000, 2),
                "failures": failures,
                "peak_rss_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)}
    finally:
        folder.cleanup()


if __name__ == "__main__":
    print(dump(run()), file=sys.stdout)
