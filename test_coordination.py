import copy
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import test_pr_state as support


ROOT = Path(__file__).parent
spec = importlib.util.spec_from_file_location("coordinated_pr_state", ROOT / "pr_state.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class CoordinationTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(prefix="pr-state-coordination-test-")
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)
        cache_patch = patch.object(module, "cache_root", return_value=self.root)
        cache_patch.start()
        self.addCleanup(cache_patch.stop)
        clock_patch = patch.object(module.time, "time", return_value=1_800_000_000)
        self.clock = clock_patch.start()
        self.addCleanup(clock_patch.stop)
        self.state = self.observation()

    def observation(self, slug="example/api", number=123, target="dev"):
        data = support.fixture()
        pr = support.pull(data)
        pr["number"] = number
        pr["baseRefName"] = target
        return module.normalize(data, self.clock.return_value, slug)

    def claim(self, state=None, owner="worker-a", **kwargs):
        return module.coordination(state or self.state, claim=owner,
                                   contact=f"local:{owner}", **kwargs)

    def test_ownership_renewal_and_offline_release(self):
        created = self.claim(after=("example/api#124",), onto="d" * 40)["claim"]
        self.assertEqual(created["pr"], "example/api#123")
        self.assertEqual(created["owner"], "worker-a")
        self.assertEqual(created["contact"], "local:worker-a")
        self.assertEqual(created["head"], self.state["head"])
        self.assertEqual(created["recorded_base"], self.state["recorded_base"])
        self.assertEqual(created["target_tip"], self.state["target_tip"])
        self.assertEqual(created["after"], ["example/api#124"])
        self.assertEqual(created["onto"], "d" * 40)
        self.assertEqual(created["expires_at"] - created["updated_at"], 900)
        with self.assertRaises(module.StateError): self.claim(owner="worker-b")
        self.clock.return_value += 60
        renewed = self.claim()["claim"]
        self.assertEqual(renewed["updated_at"], self.clock.return_value)
        self.assertEqual(renewed["expires_at"], self.clock.return_value + 900)
        with self.assertRaises(module.StateError):
            module.release_claim("example/api", 123, "worker-b")
        with patch.object(module, "observe", side_effect=AssertionError("release must work offline")):
            self.assertTrue(module.release_claim("example/api", 123, "worker-a"))
            self.assertFalse(module.release_claim("example/api", 123, "worker-a"))
        self.assertIsNone(module.coordination(self.state)["claim"])

    def test_stale_snapshot_and_expired_claim_can_be_replaced(self):
        self.claim(lease=30)
        changed = copy.deepcopy(self.state)
        changed.update(head="e" * 40, target_branch="release", target_tip="f" * 40)
        record = module.coordination(changed)["claim"]
        self.assertFalse(record["expired"])
        self.assertFalse(record["head_matches"])
        self.assertFalse(record["target_matches"])
        self.assertFalse(record["target_tip_matches"])
        self.clock.return_value += 31
        self.assertTrue(module.coordination(self.state)["claim"]["expired"])
        replaced = self.claim(owner="worker-b")["claim"]
        self.assertEqual(replaced["owner"], "worker-b")
        self.assertFalse(replaced["expired"])
        self.assertTrue(replaced["head_matches"])
        self.assertTrue(replaced["target_matches"])
        self.assertTrue(replaced["target_tip_matches"])

    def test_peers_are_scoped_and_landing_intent_is_advisory(self):
        self.claim(self.observation(number=124), owner="worker-b", intent="landing", lease=30)
        self.claim(self.observation(number=125, target="release"), owner="worker-c", intent="landing")
        self.claim(self.observation(slug="example/other", number=126), owner="worker-d", intent="landing")
        result = self.claim(intent="landing")
        self.assertEqual([peer["pr"] for peer in result["peers"]], ["example/api#124"])
        self.assertTrue(result["landing_conflict"])
        self.assertEqual(result["claim"]["expires_at"] - result["claim"]["updated_at"], 300)
        self.assertEqual(result["claim"]["intent"], "landing")
        retargeted = module.coordination(self.observation(target="release"))
        self.assertFalse(retargeted["claim"]["target_matches"])
        self.assertEqual([peer["pr"] for peer in retargeted["peers"]], ["example/api#125"])
        self.assertFalse(retargeted["landing_conflict"])
        self.clock.return_value += 31
        result = module.coordination(self.state)
        self.assertEqual(result["peers"], [])
        self.assertFalse(result["landing_conflict"])
        self.assertEqual(result["claim"]["owner"], "worker-a")

    def test_queue_entries_then_earliest_landing_claim_go_first(self):
        def ahead(number, position=None, entries=()):
            state = self.observation(number=number)
            state["merge_queue"].update(enabled=True, position=position, length=len(entries), entries=[
                {"pr": pr, "position": place, "state": "QUEUED", "candidate": None} for pr, place in entries])
            result = module.coordination(state)
            self.assertEqual(" ahead=" in module.render(dict(state, coordination=result)), bool(result["ahead"]))
            return [(item["pr"], item["via"]) for item in result["ahead"]]

        self.assertEqual(ahead(123), [])
        self.claim(self.observation(number=125), owner="worker-c", intent="landing")
        self.clock.return_value += 10
        self.claim(self.observation(number=124), owner="worker-b", intent="landing")
        self.clock.return_value += 10
        self.claim(self.observation(number=125), owner="worker-c", intent="landing")  # a renewal keeps its place
        self.assertEqual(ahead(125), [])
        self.assertEqual(ahead(124), [("example/api#125", "claim")])
        self.assertEqual(ahead(123), [("example/api#125", "claim"), ("example/api#124", "claim")])

        entries = ((126, 1), (125, 2))
        self.assertEqual(ahead(124, entries=entries), [("example/api#126", "queue"), ("example/api#125", "queue")])
        self.assertEqual(ahead(125, 2, entries), [("example/api#126", "queue")])
        self.assertEqual(ahead(126, 1, entries), [])

        self.clock.return_value += 280
        self.claim(self.observation(number=124), owner="worker-b", intent="landing")
        self.clock.return_value += 30  # the first claim lapsed, so its owner rejoins behind
        self.claim(self.observation(number=125), owner="worker-c", intent="landing")
        self.assertEqual(ahead(124), [])
        self.assertEqual(ahead(125), [("example/api#124", "claim")])

    def test_claim_requires_contact_and_bounded_lease(self):
        with self.assertRaises(module.StateError): module.coordination(self.state, claim="worker-a")
        for lease in (29, 3601):
            with self.subTest(lease=lease), self.assertRaises(module.StateError): self.claim(lease=lease)
        self.assertEqual(self.claim(lease=3600)["claim"]["expires_at"] - self.clock.return_value, 3600)
        incomplete = dict(self.state, target_tip=None)
        with self.assertRaises(module.StateError): self.claim(incomplete)

    def test_private_files_and_failed_atomic_update_preserve_record(self):
        self.claim()
        records = list(self.root.rglob("*.json"))
        self.assertTrue(records, "claim should be persisted as private JSON")
        before = {path: path.read_bytes() for path in records}
        for path in self.root.rglob("*"):
            self.assertEqual(path.stat().st_mode & 0o077, 0, str(path))
        self.clock.return_value += 60
        with patch.object(module.os, "replace", side_effect=OSError("synthetic write failure")):
            with self.assertRaises((OSError, module.StateError)): self.claim()
        self.assertEqual({path: path.read_bytes() for path in records}, before)
        self.assertEqual(module.coordination(self.state)["claim"]["updated_at"], self.clock.return_value - 60)

    def test_corrupt_json_is_not_silently_overwritten(self):
        self.claim()
        records = list(self.root.rglob("*.json"))
        self.assertTrue(records)
        records[0].write_text("{not valid JSON")
        with self.assertRaises(module.StateError) as raised: module.coordination(self.state)
        self.assertIn(records[0].name, str(raised.exception))
        with self.assertRaises(module.StateError): self.claim()
        self.assertEqual(records[0].read_text(), "{not valid JSON")

    def test_safe_renew_preserves_plan_priority_and_rejects_invalid_renewals(self):
        created = self.claim(after=("example/api#124", "example/api#124"), onto="d" * 40, intent="landing")["claim"]
        self.assertEqual(created["after"], ["example/api#124"])
        self.assertEqual(created["expires_at"] - created["updated_at"], 300)
        self.clock.return_value += 120
        renewed_ctx = module.coordination(self.state, renew="worker-a")
        self.assertTrue(renewed_ctx["renewed"])
        renewed = renewed_ctx["claim"]
        self.assertEqual(renewed["intent"], "landing")
        self.assertEqual(renewed["after"], ["example/api#124"])
        self.assertEqual(renewed["onto"], "d" * 40)
        self.assertEqual(renewed["since"], created["since"])
        self.assertEqual(renewed["expires_at"], self.clock.return_value + 300)
        with self.assertRaises(module.StateError) as conflict:
            module.coordination(self.state, renew="worker-b")
        self.assertEqual(conflict.exception.code, "CLAIM_CONFLICT")
        self.assertIn("local:worker-a", str(conflict.exception))
        self.clock.return_value += 301
        with self.assertRaises(module.StateError):
            module.coordination(self.state, renew="worker-a")

    def test_retargeting_resets_landing_priority_and_corrupt_peer_blocks_claim_write(self):
        first = self.claim(intent="landing")["claim"]
        self.clock.return_value += 20
        retargeted = self.claim(self.observation(target="release"), intent="landing")["claim"]
        self.assertEqual(retargeted["since"], self.clock.return_value)
        self.assertGreater(retargeted["since"], first["since"])
        # Corrupt peer prevents committing a replacement claim on PR 123.
        coord_dir = next((self.root / "coordination").iterdir())
        corrupt_peer = coord_dir / "124.json"
        corrupt_peer.write_text("{corrupt")
        before = (coord_dir / "123.json").read_bytes()
        self.clock.return_value += 10
        with self.assertRaises(module.StateError):
            self.claim(self.observation(target="release"), intent="working")
        self.assertEqual((coord_dir / "123.json").read_bytes(), before)

    def test_malformed_claim_fields_rejected(self):
        self.claim()
        path = next(self.root.rglob("123.json"))
        valid = path.read_text()
        for patch_fn in [
            lambda d: d.update(updated_at=True),
            lambda d: d.update(since=float("nan")),
            lambda d: d.update(pr="example/api#999"),
            lambda d: d.update(pr="other/repo#123"),
        ]:
            record = copy.deepcopy(module.json.loads(valid))
            patch_fn(record)
            path.write_text(module.json.dumps(record, allow_nan=True))
            with self.assertRaises(module.StateError):
                module.coordination(self.state)

    def test_merged_pr_retires_live_claim_clears_ahead_and_prunes_old_claims(self):
        self.claim(intent="landing")
        # Stale target shows intent(stale) instead of hiding landing.
        stale_state = copy.deepcopy(self.state)
        stale_state["target_tip"] = "f" * 40
        stale_state["coordination"] = module.coordination(stale_state)
        self.assertIn("claim=landing(stale)", module.render(stale_state))
        # Observing MERGED retires the live landing claim so peers are unblocked immediately.
        merged_state = copy.deepcopy(self.state)
        merged_state["state"] = "MERGED"
        merged_state["merge_queue"].update(enabled=True, length=1, entries=[
            {"pr": 124, "position": 1, "state": "QUEUED", "candidate": None}
        ])
        retired = module.coordination(merged_state)
        self.assertTrue(retired["claim"]["expired"])
        self.assertEqual(retired["ahead"], [])
        self.assertEqual(module.coordination(self.observation(number=124))["ahead"], [])
        with self.assertRaises(module.StateError):
            self.claim(merged_state)
        # Valid claims expired beyond CLAIM_RETENTION are pruned during coordination reads.
        self.clock.return_value += module.CLAIM_RETENTION + 10
        module.coordination(self.observation(number=124))
        self.assertFalse(list(self.root.rglob("123.json")))

    def test_incomplete_queue_reports_unknown_predecessors(self):
        state = self.observation(number=102)
        state["merge_queue"].update(
            enabled=True, position=102, length=150, entries_complete=False,
            entries=[{"pr": i, "position": i, "state": "QUEUED", "candidate": None} for i in range(1, 101)],
        )
        result = module.coordination(state)
        self.assertFalse(result["ahead_complete"])
        self.assertEqual(result["unknown_queue_predecessors"], 1)
        self.assertIn("+1unknown", module.render(dict(state, coordination=result)))
        outside = self.observation(number=200)
        outside["merge_queue"].update(
            enabled=True, position=None, length=150, entries_complete=False,
            entries=[{"pr": i, "position": i, "state": "QUEUED", "candidate": None} for i in range(1, 101)],
        )
        outside_result = module.coordination(outside)
        self.assertFalse(outside_result["ahead_complete"])
        self.assertEqual(outside_result["unknown_queue_predecessors"], 50)

    def test_renew_retires_merged_claim_and_rejects_retarget_and_lists_claims_offline(self):
        self.claim(intent="landing")
        # Renewing after a target branch change must fail instead of extending stale priority.
        retargeted = self.observation(target="release")
        with self.assertRaises(module.StateError) as err:
            module.coordination(retargeted, renew="worker-a")
        self.assertEqual(err.exception.code, "CLAIM_INVALID")
        # Offline --claims lists active claims without touching GitHub.
        with patch.object(module, "observe", side_effect=AssertionError("offline")):
            listed = module.list_claims("example/api")
        self.assertEqual(len(listed["claims"]), 1)
        self.assertEqual(listed["claims"][0]["pr"], "example/api#123")
        # Renewing an already-merged PR retires the live claim instead of raising CLAIM_INVALID.
        merged = copy.deepcopy(self.state)
        merged["state"] = "MERGED"
        retired = module.coordination(merged, renew="worker-a")
        self.assertTrue(retired["retired"])
        self.assertFalse(retired["renewed"])
        self.assertTrue(retired["claim"]["expired"])
        self.assertEqual(module.list_claims("example/api")["claims"], [])
        # Dependency cycle detection on branch coordination.
        self.claim(self.observation(number=201), owner="w1", after=("example/api#202",))
        self.claim(self.observation(number=202), owner="w2", after=("example/api#201",))
        branch_coord = module.branch_coordination("example/api", "dev", [], True)
        self.assertTrue(branch_coord["dependency_cycles"])


if __name__ == "__main__":
    unittest.main()
