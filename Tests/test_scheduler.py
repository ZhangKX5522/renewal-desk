import importlib.util
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch


BACKEND = Path(__file__).resolve().parents[1] / "Backend"
spec = importlib.util.spec_from_file_location("tested_service", BACKEND / "service.py")
service = importlib.util.module_from_spec(spec)
engine = types.ModuleType("renewal")
with patch.dict(sys.modules, {"renewal": engine}):
    spec.loader.exec_module(service)


def local(date_time):
    return datetime.fromisoformat(date_time).timestamp()


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name) / "Library/Application Support/SignWatch"
        self.agents = Path(self.tmp.name) / "Library/LaunchAgents"
        stack = [patch.object(service, "DATA", self.data), patch.object(service, "AGENTS", self.agents)]
        for item in stack:
            item.start()
            self.addCleanup(item.stop)
        self.state = {"minutes": 180, "start": "09:15", "enabled": True, "eligible_since": 0,
                      "last_slot": 0, "generation": "example", "events": []}

    def test_start_interval_daily_reset_and_wake(self):
        self.state["eligible_since"] = local("2026-12-10T00:00")
        due, nxt = service.due_and_next(self.state, local("2026-12-10T08:50"))
        self.assertIsNone(due)
        self.assertEqual(nxt, local("2026-12-10T09:15"))
        due, nxt = service.due_and_next(self.state, local("2026-12-10T19:20"))
        self.assertEqual(due, local("2026-12-10T18:15"))
        self.assertEqual(nxt, local("2026-12-10T21:15"))
        self.state["last_slot"] = due
        self.assertIsNone(service.due_and_next(self.state, local("2026-12-10T19:23"))[0])
        due, nxt = service.due_and_next(self.state, local("2026-12-10T23:59"))
        self.assertEqual(nxt, local("2026-12-11T09:15"))
        missed, nxt = service.due_and_next(self.state, local("2026-12-11T00:01"))
        self.assertEqual(missed, local("2026-12-10T21:15"))
        self.assertEqual(nxt, local("2026-12-11T09:15"))
        self.state["last_slot"] = missed
        self.assertIsNone(service.due_and_next(self.state, local("2026-12-11T00:02"))[0])

    def test_enable_cutoff_and_pause(self):
        self.state["eligible_since"] = local("2026-12-10T18:20")
        due, nxt = service.due_and_next(self.state, local("2026-12-10T18:21"))
        self.assertIsNone(due)
        self.assertEqual(nxt, local("2026-12-10T21:15"))
        self.state["enabled"] = False
        self.assertEqual(service.due_and_next(self.state, local("2026-12-10T21:15")), (None, None))

    def test_dst_daily_schedule(self):
        with patch.dict(os.environ, {"TZ": "America/Los_Angeles"}):
            time.tzset()
            try:
                self.state.update(minutes=1440, start="02:30")
                spring_day = datetime.fromisoformat("2026-03-08").date()
                self.assertEqual(service.slots_for_day(spring_day, self.state), [local("2026-03-08T03:30")])
                self.state["start"] = "01:30"
                fall_day = datetime.fromisoformat("2026-11-01").date()
                self.assertEqual(len(service.slots_for_day(fall_day, self.state)), 1)
            finally:
                self.addCleanup(time.tzset)

    def test_configure_waits_for_in_progress_install_before_reloading_worker(self):
        service.save_state(self.state)
        started = Event()
        def change():
            started.set()
            service.configure(1440, "22:00", False)
        with ThreadPoolExecutor(max_workers=1) as executor, patch.object(service, "ensure_agent") as ensure:
            with service.locked(self.data / ".work.lock"):
                job = executor.submit(change)
                self.assertTrue(started.wait(timeout=2))
                with self.assertRaisesRegex(RuntimeError, "正在执行"):
                    service.run_checks(True)
                ensure.assert_not_called()
            job.result(timeout=2)
            ensure.assert_called_once_with(service.read_state())
        self.assertFalse(service.read_state()["enabled"])
        for minutes, start in [(0, "09:00"), (1441, "09:00"), (1, "25:00")]:
            with self.assertRaises(ValueError):
                service.validate_schedule(minutes, start)

    def test_refresh_plan_uses_only_matching_calendar_minutes(self):
        (self.data / "Runtime").mkdir(parents=True)
        (self.data / "Runtime/service.py").touch()
        for start, minutes in [("00:00", 600), ("09:14", 37), ("01:17", 1), ("00:00", 60),
                               ("23:59", 1440), ("00:01", 2), ("00:00", 1)]:
            with self.subTest(start=start, minutes=minutes):
                self.state.update(minutes=minutes, start=start)
                config = service.agent_payload(self.state)
                self.assertTrue(config["RunAtLoad"])
                self.assertNotIn("StartInterval", config)
                entries = config["StartCalendarInterval"]
                wall = {h * 60 + m for entry in entries
                        for h in ([entry["Hour"]] if "Hour" in entry else range(24))
                        for m in ([entry["Minute"]] if "Minute" in entry else range(60))}
                h, m = map(int, start.split(":"))
                self.assertEqual(wall, set(range(60*h+m, 1440, minutes)))
                if minutes == 1:
                    self.assertLess(len(entries), 85)
        self.state["enabled"] = False
        config = service.agent_payload(self.state)
        self.assertNotIn("StartCalendarInterval", config)
        self.assertNotIn("RunAtLoad", config)
        self.assertNotIn("StartInterval", config)

    def test_failed_configure_restores_schedule(self):
        service.save_state(self.state)
        with patch.object(service, "ensure_agent", side_effect=RuntimeError("bootstrap failed")):
            with self.assertRaisesRegex(RuntimeError, "bootstrap failed"):
                service.configure(5, "14:27", False)
        self.assertEqual(service.read_state(), self.state)

    def test_replaces_existing_minute_timer_and_removes_wakeups_when_paused(self):
        runtime = self.data / "Runtime/service.py"
        runtime.parent.mkdir(parents=True)
        runtime.touch()
        self.agents.mkdir()
        path = self.agents / f"{service.LABEL}.plist"
        old = service.agent_payload(self.state)
        del old["StartCalendarInterval"]
        old["StartInterval"] = 60
        path.write_bytes(plistlib.dumps(old))
        commands = []
        def ctl(verb, *args, **kwargs):
            commands.append(verb)
            return True
        with patch.object(service, "launchctl", side_effect=ctl):
            service.ensure_agent(self.state)
            self.assertEqual(commands, ["print", "bootout", "bootstrap"])
            config = plistlib.loads(path.read_bytes())
            self.assertNotIn("StartInterval", config)
            self.assertEqual(config["StartCalendarInterval"], service.calendar_intervals(self.state))
            commands.clear()
            service.ensure_agent(self.state)
            self.assertEqual(commands, ["print"])
            self.state["enabled"] = False
            service.ensure_agent(self.state)
        paused = plistlib.loads(path.read_bytes())
        self.assertFalse({"StartInterval", "StartCalendarInterval", "RunAtLoad"}.intersection(paused))

    def test_bounded_event_history(self):
        self.state["events"] = list(range(service.MAX_EVENTS))
        service.save_state(self.state)
        service.record({"message": "latest"})
        actual = service.read_state()["events"]
        self.assertEqual(len(actual), service.MAX_EVENTS)
        self.assertEqual(actual[0], {"message": "latest"})

    def test_job_migration_and_rollback(self):
        (self.data / "Runtime").mkdir(parents=True)
        (self.data / "Runtime/service.py").touch()
        self.agents.mkdir(parents=True)
        legacy = self.agents / f"{service.LEGACY}.plist"
        legacy_payload = plistlib.dumps({"Label": service.LEGACY, "ProgramArguments": [
            "/usr/bin/python3", str(self.data.parent / "PiliNara/refresh.py")]})
        legacy.write_bytes(legacy_payload)
        registered = {service.LEGACY}

        def ctl(verb, target, *args, required=True):
            label = Path(target).name
            if verb == "print":
                return label in registered
            if verb == "bootstrap":
                registered.add(Path(args[0]).stem)
            if verb == "bootout":
                registered.remove(label)
            return True

        real_unlink = Path.unlink

        def fail_legacy_unlink(path, *args, **kwargs):
            if path == legacy:
                raise OSError("simulated failure")
            return real_unlink(path, *args, **kwargs)

        with patch.object(service, "launchctl", side_effect=ctl):
            with patch.object(Path, "unlink", fail_legacy_unlink), self.assertRaisesRegex(OSError, "simulated failure"):
                service.ensure_agent(self.state)
            self.assertEqual(registered, {service.LEGACY})
            self.assertEqual(legacy.read_bytes(), legacy_payload)
            self.assertFalse((self.agents / f"{service.LABEL}.plist").exists())
            service.ensure_agent(self.state)
            service.ensure_agent(self.state)
        self.assertFalse(legacy.exists())
        self.assertEqual(registered, {service.LABEL})
        self.assertEqual((self.data / "Migration" / legacy.name).read_bytes(), legacy_payload)
        config = plistlib.loads((self.agents / f"{service.LABEL}.plist").read_bytes())
        self.assertEqual(config["ProgramArguments"], ["/usr/bin/python3", str(self.data / "Runtime/service.py"), "tick"])

    def test_headless_tick_handles_failure_then_deduplicates(self):
        # New OS process launches only the installed service, just like launchd, with no GUI.
        runtime = self.data / "Runtime"
        runtime.mkdir(parents=True)
        shutil.copyfile(BACKEND / "service.py", runtime / "service.py")
        (runtime / "renewal.py").write_text("""
def list_apps(data):
    return [{"id":"first","name":"First"},{"id":"second","name":"Second"}]
def renew(data, app, manual):
    if app == "first":
        raise RuntimeError("fixture: cable unplugged")
    return {"status":"current","message":"OK"}
""")
        self.state.update(start="00:00", minutes=1440)
        service.save_state(self.state)
        for _ in range(2):
            proc = subprocess.run([sys.executable, str(runtime / "service.py"), "tick"],
                                  env=dict(os.environ, HOME=self.tmp.name), text=True, capture_output=True)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertTrue(json.loads(proc.stdout)["ok"])
        state = service.read_state()
        self.assertEqual([(e["app_id"], e["status"], e["source"]) for e in state["events"]],
                         [("second", "current", "automatic"), ("first", "error", "automatic")])
        self.assertGreater(state["last_slot"], 0)


if __name__ == "__main__":
    unittest.main()
