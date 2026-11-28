import unittest

from scheduler_core import ReplayExpired, ReplayManager, Scheduler, SCENE_LIMIT


class ReplayTest(unittest.TestCase):
    def setUp(self):
        self.live = Scheduler(steps_per_tick=1, save_delay_ticks=1)
        self.manager = ReplayManager()

    def _live_with_pending_save(self):
        live = Scheduler(steps_per_tick=1, save_delay_ticks=2)
        live.submit_job("single", pausable=True, target_steps=0)
        live.submit_job("single", pausable=True, target_steps=0)
        live.tick(2)
        live.set_hold_receipts("node-1", True)
        live.submit_job("dual", target_steps=0)
        live.tick(1)  # checkpoint requested; save is not due for another tick
        return live

    def _start_dual_with_held_node1(self, hold_node: str = "node-1"):
        a = self.live.submit_job("single", pausable=True, target_steps=0)
        b = self.live.submit_job("single", pausable=True, target_steps=0)
        self.live.tick(2)
        self.live.set_hold_receipts(hold_node, True)
        dual = self.live.submit_job("dual", target_steps=0)
        self.live.tick(1)
        scene_tick = self.live.tick_count
        scene = self.live.find_scene(self.live.round_id, scene_tick)
        session = self.manager.start(scene)
        return a, b, dual, session

    def test_scenes_keep_only_newest_twenty_completed_ticks(self):
        for _ in range(25):
            self.live.tick(1)
        self.assertEqual(len(self.live.scenes), SCENE_LIMIT)
        ticks = [scene.tick for scene in self.live.scenes]
        self.assertEqual(ticks, list(range(6, 26)))
        with self.assertRaises(ReplayExpired):
            self.live.find_scene(self.live.round_id, 1)
        # Same tick in a new (reset) round must not satisfy an old entry.
        old_round = self.live.round_id
        self.live.reset()
        self.live.tick(7)
        with self.assertRaises(ReplayExpired):
            self.live.find_scene(old_round, 7)
        # The new round's own scene opens normally.
        scene = self.live.find_scene(self.live.round_id, 7)
        self.assertEqual(scene.tick, 7)

    def test_replay_runs_on_copy_and_never_touches_live(self):
        _, _, dual, session = self._start_dual_with_held_node1()
        replay = session.replay

        held = [r for r in replay.receipts.values() if r.status == "held"]
        self.assertEqual(len(held), 1)
        replay.release_receipt(held[0].id)

        self.assertEqual(self.live.jobs[dual["id"]].status, "preparing")
        self.assertEqual(
            sum(1 for r in self.live.receipts.values() if r.status == "held"), 1
        )
        self.assertEqual(replay.jobs[dual["id"]].status, "running")
        for node in replay.nodes.values():
            self.assertEqual(node.state, "dual")

        # Advancing the replay changes only the copy.
        live_tick = self.live.tick_count
        replay.tick(2)
        self.assertEqual(replay.tick_count, live_tick + 2)
        self.assertEqual(self.live.tick_count, live_tick)

    def test_held_receipt_in_replay_can_release_after_live_handled_it(self):
        _, _, _, session = self._start_dual_with_held_node1()
        replay = session.replay
        held_id = next(
            rid for rid, r in replay.receipts.items() if r.status == "held"
        )

        # Live operator later releases the same receipt; the replay copy still
        # holds its own copy of it and must allow the replay-only release.
        self.live.release_receipt(held_id)
        self.assertEqual(self.live.receipts[held_id].status, "applied")
        self.assertEqual(replay.receipts[held_id].status, "held")

        result = replay.release_receipt(held_id)
        self.assertEqual(result["status"], "applied")
        self.assertEqual(
            replay._find_job_by_status("running", kind="dual") is not None, True
        )

    def test_pending_save_fires_according_to_remaining_ticks_in_replay(self):
        # A scene captured while saves are pending: advancing the replay by the
        # remaining due ticks must produce receipts inside the copy.
        live = self._live_with_pending_save()
        self.assertEqual(live.nodes["node-1"].state, "checkpointing")
        self.assertEqual(live.nodes["node-2"].state, "checkpointing")
        pending = live.nodes["node-1"].pending
        remaining = pending["due_tick"] - live.tick_count
        self.assertEqual(remaining, 1)
        # The scene predates the receipts, which do not exist yet.
        self.assertEqual(len(live.receipts), 0)

        scene = live.find_scene(live.round_id, live.tick_count)
        session = self.manager.start(scene)
        replay = session.replay
        self.assertIsNotNone(replay.nodes["node-1"].pending)
        self.assertIsNotNone(replay.nodes["node-2"].pending)
        replay.tick(remaining)
        # node-1 withholds its receipt, node-2 applies immediately.
        statuses = sorted(r.status for r in replay.receipts.values())
        self.assertEqual(statuses, ["applied", "held"])

        # The live scheduler never advanced, so its saves are still pending.
        self.assertIsNotNone(live.nodes["node-1"].pending)
        self.assertEqual(len(live.receipts), 0)

    def test_old_round_scene_expires_after_live_reset_but_open_replay_continues(self):
        _, _, _, session = self._start_dual_with_held_node1()
        old_round = self.live.round_id
        source_tick = session.source_tick

        self.live.reset()
        # New round may reach the same tick number; the old entry still expires.
        self.live.tick(source_tick)
        self.assertEqual(self.live.round_no, 2)
        with self.assertRaises(ReplayExpired):
            self.live.find_scene(old_round, source_tick)

        # The already-opened replay is untouched and still operates.
        same = self.manager.get(session.id)
        self.assertEqual(same.replay.tick_count, source_tick)
        held_id = next(
            rid for rid, r in same.replay.receipts.items() if r.status == "held"
        )
        same.replay.release_receipt(held_id)
        self.assertEqual(same.replay.receipts[held_id].status, "applied")

    def test_restart_rebuilds_original_scene_after_eviction_and_reset(self):
        _, _, dual, session = self._start_dual_with_held_node1()
        replay = session.replay
        held_id = next(
            rid for rid, r in replay.receipts.items() if r.status == "held"
        )
        replay.release_receipt(held_id)
        replay.tick(3)
        self.assertEqual(replay.jobs[dual["id"]].status, "running")

        # Source scene is long evicted and the live round is reset; restart must
        # still rebuild from the snapshot stored inside the session.
        self.live.reset()
        for _ in range(25):
            self.live.tick(1)
        restarted = self.manager.restart(session.id)
        self.assertEqual(restarted.restart_count, 1)
        self.assertEqual(restarted.replay.tick_count, session.source_tick)
        self.assertEqual(
            restarted.replay.receipts[held_id].status, "held"
        )
        self.assertEqual(restarted.replay.jobs[dual["id"]].status, "preparing")

    def test_replay_can_try_different_release_orders_and_save_failure(self):
        # Scene where both save requests are still pending, so the replay can
        # choose between a clean release order and a simulated failure.
        live = Scheduler(steps_per_tick=1, save_delay_ticks=2)
        s1 = live.submit_job("single", pausable=True, target_steps=0)
        s2 = live.submit_job("single", pausable=True, target_steps=0)
        live.tick(2)
        live.set_hold_receipts("node-1", True)
        dual = live.submit_job("dual", target_steps=0)
        live.tick(1)  # both nodes checkpointing, saves due two ticks later
        self.assertIsNotNone(live.nodes["node-1"].pending)
        self.assertIsNotNone(live.nodes["node-2"].pending)

        session = self.manager.start(
            live.find_scene(live.round_id, live.tick_count)
        )

        # Order 1: let both saves succeed, then release the held node-1 receipt.
        replay = session.replay
        replay.tick(2)
        held_id = next(
            rid for rid, r in replay.receipts.items() if r.status == "held"
        )
        replay.release_receipt(held_id)
        self.assertEqual(replay.jobs[dual["id"]].status, "running")

        # Restart and instead force node-2's save to fail.
        restarted = self.manager.restart(session.id)
        replay2 = restarted.replay
        replay2.simulate_save_failure("node-2", True)
        replay2.tick(2)
        self.assertEqual(replay2.jobs[dual["id"]].status, "start_failed")
        self.assertIn("node-2", replay2.jobs[dual["id"]].error)
        # The paused node-1 single resumes from its checkpoint in the copy.
        self.assertEqual(replay2.jobs[s1["id"]].status, "running")
        self.assertEqual(replay2.jobs[s2["id"]].status, "running")

        # The live scheduler was never affected by either experiment.
        self.assertEqual(live.jobs[dual["id"]].status, "preparing")
        self.assertIsNotNone(live.nodes["node-1"].pending)


if __name__ == "__main__":
    unittest.main()
