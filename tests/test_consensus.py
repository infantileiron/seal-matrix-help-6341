import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from app.access import Actor
from app.domain.contracts import POLICY, RECORDS
from app.domain.engine import evaluate
from app.domain.workflow import apply
from app.errors import Conflict
from tests.support import CatalogCase, VIEWER, nonempty_example

CONTEXT = {"actor": "desk", "role": "viewer", "revision": 1, "generation": 1}
QUERY = {"text": "窄沿盒装哪个圈"}


def credential(key, station, part, edition, model="C12", text=None):
    return {"id": key, "kind": "fit", "model": model, "part": part, "edition": edition,
            "scope": "public", "station": station,
            "text": text or f"{station} 的 {model} 按 {part} 装配。"}


class StationConsensusTests(CatalogCase):
    def rows(self, *extra):
        return list(RECORDS) + list(extra)

    def answer(self, rows):
        return evaluate(QUERY, rows, POLICY, CONTEXT)

    def test_same_credential_recorded_twice_is_one_vote(self):
        rows = self.rows(
            credential("E-1", "东门", "SEAL-T", 1),
            credential("W-1", "西门", "SEAL-S", 1),
            credential("W-2", "西门", "SEAL-S", 1),  # duplicate submission
        )
        result = self.answer(rows)
        self.assertEqual(result["status"], "conflict")
        self.assertEqual(result["stations"], 2)
        self.assertEqual(result["shares"], {"SEAL-S": 0.5, "SEAL-T": 0.5})

    def test_west_duplicate_does_not_block_a_shared_answer(self):
        rows = self.rows(
            credential("E-1", "东门", "SEAL-S", 1),
            credential("W-1", "西门", "SEAL-S", 1),
            credential("W-2", "西门", "SEAL-S", 1),  # same credential recorded twice
        )
        result = self.answer(rows)
        self.assertEqual((result["status"], result["part"]), ("supported", "SEAL-S"))
        self.assertEqual((result["stations"], result["shares"]), (2, {"SEAL-S": 1.0}))
        self.assertEqual({item["station"] for item in result["items"]}, {"东门", "西门"})

    def test_retry_with_newer_edition_does_not_add_stations(self):
        rows = self.rows(
            credential("E-1", "东门", "SEAL-T", 1),
            credential("W-1", "西门", "SEAL-S", 1),
            credential("W-2", "西门", "SEAL-T", 2),  # west corrected itself
        )
        result = self.answer(rows)
        self.assertEqual((result["status"], result["part"], result["stations"]), ("supported", "SEAL-T", 2))
        self.assertEqual(result["shares"], {"SEAL-T": 1.0})

    def test_readback_reports_support_and_station_ids(self):
        rows = self.rows(
            credential("E-1", "东门", "SEAL-T", 1),
            credential("W-1", "西门", "SEAL-T", 1),
        )
        result = self.answer(rows)
        self.assertEqual(result["stations"], 2)
        self.assertEqual(result["shares"], {"SEAL-T": 1.0})
        self.assertEqual({source["station"] for source in result["support"]["sources"]}, {"东门", "西门"})
        self.assertEqual({item["id"] for item in result["items"]}, {"E-1", "W-1"})

    def test_east_new_number_and_west_old_number_fails_closed(self):
        rows = self.rows(
            credential("E-1", "东门", "SEAL-T", 2),
            credential("W-1", "西门", "SEAL-S", 1),
        )
        result = self.answer(rows)
        self.assertEqual(result["status"], "conflict")
        self.assertEqual(result["items"], [])
        self.assertEqual(result["shares"], {"SEAL-S": 0.5, "SEAL-T": 0.5})

    def test_single_station_mis_record_fails_closed(self):
        rows = self.rows(
            credential("E-1", "东门", "SEAL-T", 1),
            credential("E-2", "东门", "SEAL-W", 1),  # same station, same edition, two parts
        )
        self.assertEqual(self.answer(rows)["status"], "insufficient_evidence")

    def test_station_scoped_question_answers_from_that_station(self):
        rows = self.rows(
            credential("E-1", "东门", "SEAL-T", 2),
            credential("W-1", "西门", "SEAL-S", 1),
        )
        result = evaluate({**QUERY, "station": "东门"}, rows, POLICY, CONTEXT)
        self.assertEqual((result["status"], result["part"], result["stations"]), ("supported", "SEAL-T", 1))

    def test_general_catalog_row_does_not_cast_a_station_vote(self):
        rows = self.rows(
            credential("E-1", "东门", "SEAL-T", 1),
            credential("W-1", "西门", "SEAL-S", 1),
        )
        result = self.answer(rows)
        self.assertEqual(result["stations"], 2)
        self.assertNotIn("SE-C12", {source["id"] for source in result["support"]["sources"]})

    def test_withdrawal_removes_a_station_vote(self):
        withdrawn = apply("revoke-reference", {"id": "SE-C12", "edition": 1}, RECORDS, POLICY, {})
        rows = [withdrawn["changes"][0] if row["id"] == "SE-C12" else row for row in RECORDS]
        rows = rows + [credential("E-1", "东门", "SEAL-T", 1), credential("W-1", "西门", "SEAL-T", 1)]
        result = evaluate(QUERY, rows, POLICY, CONTEXT)
        self.assertEqual((result["status"], result["part"]), ("supported", "SEAL-T"))


class SnapshotConsistencyTests(CatalogCase):
    def test_answer_is_pinned_to_one_generation_during_concurrent_writes(self):
        generation = self.seed()
        query = {"text": "M00001 装哪个密封圈"}
        ingest = {"events": [
            {"id": f"BULK-{index:04d}", "sequence": 1,
             "record": {"id": f"BULK-{index:04d}", "kind": "fit", "model": f"M{index:05d}",
                        "part": "SEAL-T", "edition": 1, "scope": "public",
                        "text": f"M{index:05d} 使用 SEAL-T。"}}
            for index in range(400)]}
        results, errors = [], []

        def write_and_query(index):
            try:
                if index % 4 == 0:
                    self.edit("ingest", ingest, f"bulk-{index}")
                else:
                    result = self.catalog.search(VIEWER, query)
                    results.append((result["generation"], result["revision"], result["snapshot"]))
            except Conflict:
                pass
            except Exception as error:  # noqa: BLE001 - surfaced as a failure below
                errors.append(repr(error))

        with ThreadPoolExecutor(max_workers=12) as pool:
            list(pool.map(write_and_query, range(40)))
        self.assertEqual(errors, [])
        self.assertTrue(results)
        # Every answer came from one immutable snapshot of the published generation.
        self.assertEqual({item[0] for item in results}, {generation})
        self.assertEqual(len({item[2] for item in results}), 1)

    def test_release_failure_keeps_the_previous_answer_available(self):
        generation = self.seed()
        query, expected = nonempty_example()
        before = self.catalog.search(VIEWER, query)
        bad = self.edit("stage", {"policy": {"aliases": {}, "scopes": "broken"}}, "bad-policy")
        with self.assertRaises(Conflict):
            self.edit("publish", {"revision": bad["revision"], "expected_generation": generation,
                                  "require_match": True}, "failed-publish")
        after = self.catalog.search(VIEWER, query)
        self.assertEqual((after["generation"], after["snapshot"]), (generation, before["snapshot"]))
        self.assertEqual(after["items"][0]["id"], expected)

    def test_repeated_queries_share_one_compiled_snapshot(self):
        self.seed()
        actor = Actor("cache-auditor", "viewer")
        barrier = Barrier(16)
        seen = []

        def query(_):
            barrier.wait(timeout=5)
            result = self.catalog.search(actor, {"text": "C20 装哪个密封圈"})
            seen.append(result["snapshot"])

        with ThreadPoolExecutor(max_workers=16) as pool:
            list(pool.map(query, range(16)))
        self.assertEqual(len(set(seen)), 1)
        self.assertEqual(seen, [seen[0]] * 16)
