#!/usr/bin/env python3
"""Verify the installed runtime using synthetic data and a blocked network."""

import argparse
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import socket
import sys
import tempfile
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

import codex_chat_worker
from codex_chat_worker.config import Config
from codex_chat_worker.security import SecretGuard
from codex_chat_worker.session import SessionInbox
from codex_chat_worker.store import Store


def timing_metrics(calls, delivered_at, interval):
    wall_elapsed = calls[1][0] - calls[0][0]
    monotonic_elapsed = calls[1][1] - calls[0][1]
    deadline_lag = calls[1][0] - (delivered_at + interval)
    clock_difference = wall_elapsed - monotonic_elapsed
    return dict(wall_elapsed_seconds=round(wall_elapsed, 6),
                monotonic_elapsed_seconds=round(monotonic_elapsed, 6),
                seconds_after_persisted_deadline=round(deadline_lag, 6),
                clock_difference_seconds=round(clock_difference, 6),
                delivered_before_persisted_deadline=deadline_lag < 0,
                passed=(0 <= deadline_lag < 3 and interval <= wall_elapsed < interval + 3
                        and abs(clock_difference) < 1))


def wall_clock_check():
    calls = []
    with tempfile.TemporaryDirectory() as directory:
        cfg = Config(own_user_id="synthetic-worker",
                     conversation_ids=("example-chat",), mode="draft",
                     state_dir=Path(directory) / "state",
                     session_thread_id="00000000-0000-4000-8000-000000000001")
        store = Store(cfg.state_dir)
        inbox = SessionInbox(cfg, store, SecretGuard([]), ("example-python",))

        def add(message_id):
            assert inbox.accept(dict(conversation_id="example-chat",
                                     message_id=message_id, sender_id="example-peer",
                                     created_at=time.time() + 0.001, text="Synthetic fixture",
                                     thread_id=""))
            return store.db.execute("SELECT id FROM session_inbox WHERE source_id=?",
                                    (message_id,)).fetchone()[0]

        def queue(*args, **kwargs):
            calls.append((time.time(), time.monotonic()))
            return SimpleNamespace(returncode=0, stderr="")

        try:
            first = add("synthetic-first")
            assert inbox.route_one(queue)
            accepted = time.monotonic()
            delivered_at = store.db.execute(
                "SELECT delivered_at FROM session_chat_delivery").fetchone()[0]
            inbox.batches.ack(first)
            second = add("synthetic-second")
            assert not inbox.route_one(queue)
            # Closing and reopening the store exercises durable deadlines.
            store.close()
            store = Store(cfg.state_dir)
            inbox = SessionInbox(cfg, store, SecretGuard([]), ("example-python",))
            assert store.db.execute(
                "SELECT delivered_at FROM session_chat_delivery").fetchone()[0] == delivered_at
            while time.monotonic() - accepted < 599:
                time.sleep(max(0, min(1, 599 - (time.monotonic() - accepted))))
                assert not inbox.route_one(queue)
            add("synthetic-near-deadline")
            assert store.db.execute(
                "SELECT delivered_at FROM session_chat_delivery").fetchone()[0] == delivered_at
            held_at_599 = not inbox.route_one(queue)
            assert held_at_599
            deadline = time.monotonic() + 4
            while not inbox.route_one(queue):
                assert time.monotonic() < deadline, "batch missed eligibility"
                time.sleep(0.05)
            metrics = timing_metrics(calls, delivered_at, cfg.session_delivery_interval_seconds)
            members = [event["source_id"] for event in inbox.batches.events(second)]
            assert members == ["synthetic-second", "synthetic-near-deadline"]
            inbox.batches.ack(second)
            return dict(**metrics, held_at_599=held_at_599,
                        accepted_batches=len(calls), merged_message_ids=members,
                        restart_preserved_deadline=True, queue="mocked",
                        clock="persisted wall-clock deadline with independent monotonic measurement")
        finally:
            store.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--wall-clock", action="store_true")
    parser.add_argument("--all-tests", action="store_true", help="Run every archived test module against the installed wheel")
    args = parser.parse_args()
    package = Path(codex_chat_worker.__file__).resolve().parent
    assert package.is_relative_to(Path(sys.prefix).resolve()), "requires installed package"
    manifest = json.loads((Path(sys.prefix).parent / "deployment-manifest.json").read_text())
    verified = 0
    for name, digest in manifest["source_file_digests"].items():
        if name.startswith("src/codex_chat_worker/"):
            installed = package / name.removeprefix("src/codex_chat_worker/")
            assert hashlib.sha256(installed.read_bytes()).hexdigest() == digest, name
            verified += 1
    # The test helper normally inserts checkout source into sys.path. Bypass it
    # so these existing tests exercise only the installed wheel.
    sys.modules["support"] = ModuleType("support")
    test_root = Path(__file__).resolve().parents[1] / "tests"
    paths = sorted(test_root.glob("test_*.py")) if args.all_tests else [test_root / "test_session_batches.py"]
    suite = unittest.TestSuite()
    for test_path in paths:
        spec = importlib.util.spec_from_file_location("installed_" + test_path.stem, test_path)
        tests = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = tests
        spec.loader.exec_module(tests)
        suite.addTests(unittest.defaultTestLoader.loadTestsFromModule(tests))
    log = io.StringIO()
    with patch.object(socket, "socket", side_effect=AssertionError("network forbidden")):
        result = unittest.TextTestRunner(stream=log, verbosity=2).run(suite)
        assert Path(codex_chat_worker.__file__).resolve().parent == package
        report = dict(runtime=Path(sys.prefix).parent.name, source_digest=manifest["source_digest"],
                      installed_files_matched=verified, synthetic_data_only=True,
                      network="blocked", test_modules=[path.stem for path in paths], tests_run=result.testsRun,
                      tests_passed=result.wasSuccessful(), test_output=log.getvalue())
        if result.wasSuccessful() and args.wall_clock:
            print("Installed tests passed. Starting real 600-second isolated timing check.", flush=True)
            try:
                report["wall_clock"] = wall_clock_check()
            except Exception as error:
                report["wall_clock"] = dict(passed=False, error_type=type(error).__name__)
    report["passed"] = report["tests_passed"] and report.get("wall_clock", {}).get("passed", True)
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({k: v for k, v in report.items() if k != "test_output"}, indent=2))
    return int(not report["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
