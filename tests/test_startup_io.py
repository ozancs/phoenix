"""Startup I/O threading and lifecycle tests; not a real MCU latency test."""
import threading
import unittest
from unittest.mock import patch

import test_adapter
from test_adapter import Command
from klippy.extras.phoenix import Phoenix
import klippy.extras.phoenix_core as core


class StartupIOTests(unittest.TestCase):
    setUp = test_adapter.AdapterTests.setUp
    saved_job = test_adapter.AdapterTests.saved_job
    interrupted = test_adapter.AdapterTests.interrupted

    def test_hash_drain_and_fsync_run_off_main_with_callback_progress(self):
        p = self.interrupted()
        self.printer.sd.from_sd = True
        entered, released = threading.Event(), threading.Event()
        trace, callbacks = [], []
        identity, fsync, flush = core.file_identity, core.os.fsync, p.writer.drain

        def hash_file(*args):
            trace.append(("hash", threading.current_thread().name))
            entered.set()
            if not released.wait(2.):
                raise RuntimeError("Reactor did not progress during I/O")
            return identity(*args)

        def sync(fd):
            trace.append(("fsync", threading.current_thread().name))
            return fsync(fd)

        def drain():
            trace.append(("drain", threading.current_thread().name))
            return flush()

        def tick():
            callbacks.append(True)
            self.assertTrue(p.busy)
            self.assertFalse(p.active)
            self.assertEqual(p.phase, "starting")
            self.assertEqual(p.job["id"], "job1")
            p._sample(100.)  # Must not publish the old job during the transaction.
            if entered.is_set():
                released.set()

        self.printer.reactor.on_wait = tick
        with patch.object(core, "file_identity", hash_file), patch.object(core.os, "fsync", sync), patch.object(p.writer, "drain", drain):
            p.cmd_START(Command())
        self.assertTrue(callbacks)
        self.assertTrue(all(name == "phoenix-startup-io" for _, name in trace))
        self.assertEqual({stage for stage, _ in trace}, {"hash", "fsync", "drain"})
        self.assertEqual(p.phase, "recording")
        self.assertEqual(p.journal.load()["id"], p.job["id"])
        self.assertFalse(p.busy)
        self.assertIn("file_hash_ms", p.startup_timing)
        self.assertIn("old_recovery_close_ms", p.startup_timing)
        self.assertIn("journal_slot_2_ms", p.startup_timing)
        self.assertEqual(self.printer.gcode.commands, [])

    def test_start_failure_is_retried_until_the_print_is_recorded(self):
        p, sd = self.phoenix, self.printer.sd
        sd.from_sd = True
        self.printer.stats["state"] = "printing"
        with patch.object(core.os, "fsync", side_effect=OSError("disk unavailable")), \
             self.assertLogs(level="ERROR") as logs:
            p.cmd_START(Command())
            delays = [p._sample(100.) - 100. for _ in range(6)]
        self.assertEqual(len(logs.records), 1)  # The same message is logged once.
        self.assertEqual(delays, [1., 2., 4., 8., 10., 10.])
        self.assertFalse(p.active)
        self.assertFalse(p.busy)
        self.assertIn("disk unavailable", p.get_status(100.)["recording_warning"])
        self.assertIn("error", p.startup_timing)
        p._sample(100.)
        self.assertTrue(p.active)
        self.assertEqual(p.phase, "recording")
        self.assertIsNone(p.get_status(100.)["recording_warning"])
        self.assertEqual(self.printer.toolhead.moves, [])

    def test_failed_start_is_dropped_when_its_print_ends(self):
        p = self.phoenix
        self.printer.sd.from_sd = True
        with patch.object(core, "file_identity", side_effect=OSError("unreadable")), \
             self.assertLogs(level="ERROR"):
            p.cmd_START(Command())
        self.printer.stats["state"] = "cancelled"
        p._sample(100.)
        self.assertEqual(p.phase, "idle")
        self.assertIsNone(p.start_file)

    def test_unreadable_old_journal_does_not_stop_the_next_print(self):
        directory = self.root / "state"
        directory.mkdir()
        for slot in (0, 1):
            (directory / ("journal-%d.json" % slot)).write_text("{torn")
        with self.assertLogs(level="ERROR"):
            boot = Phoenix(self.config)
            boot._ready()
        self.assertEqual(boot.phase, "blocked")
        self.printer.sd.from_sd = True
        boot.cmd_START(Command())
        self.addCleanup(boot.writer.flush)
        self.assertEqual(boot.phase, "recording")
        self.assertEqual((directory / "journal-0.damaged").read_text(), "{torn")

    def run_changed_context(self, change):
        self.printer.sd.from_sd = True
        release = threading.Event()
        identity = core.file_identity

        def slow_hash(*args):
            if not release.wait(2.):
                raise RuntimeError("test completion timeout")
            return identity(*args)

        def tick():
            if not release.is_set():
                change()
                release.set()

        self.printer.reactor.on_wait = tick
        with patch.object(core, "file_identity", slow_hash):
            self.phoenix.cmd_START(Command())
        self.assertFalse(self.phoenix.active)
        self.assertFalse(self.phoenix.busy)
        self.assertEqual(self.phoenix.phase, "idle")
        self.assertEqual(self.phoenix.journal.load()["phase"], "not_started")

    def test_shutdown_while_hashing_cannot_reactivate_recording(self):
        self.run_changed_context(self.phoenix._shutdown)

    def test_replaced_source_while_hashing_is_not_recorded(self):
        self.run_changed_context(lambda: setattr(self.printer.sd, "current_file", object()))

    def test_duplicate_hook_does_not_repeat_io(self):
        self.printer.sd.from_sd = True
        self.phoenix.cmd_START(Command())
        with patch.object(core, "file_identity", side_effect=AssertionError("duplicate hash")):
            self.phoenix.cmd_START(Command())
