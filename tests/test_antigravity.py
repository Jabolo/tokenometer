from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from tokenometer.aggregate import summarize
from tokenometer.capture import canonicalize
from tokenometer.collectors.antigravity import _readonly_snapshot, collect, discover_roots
from tokenometer.receipts import validate_receipt


def _varint(value: int) -> bytes:
    out = bytearray()
    while value > 0x7F:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _field_varint(number: int, value: int) -> bytes:
    return _varint((number << 3) | 0) + _varint(value)


def _field_bytes(number: int, value: bytes) -> bytes:
    return _varint((number << 3) | 2) + _varint(len(value)) + value


def _timestamp(seconds: int, nanos: int = 0) -> bytes:
    return _field_varint(1, seconds) + _field_varint(2, nanos)


def _usage(
    *,
    fresh: int = 10,
    output: int = 20,
    cache_write: int | None = 2,
    cache_read: int | None = 3,
    reasoning: int = 5,
    visible: int = 15,
    model_enum: int = 246,
    message_id: str = "message-1",
    response_id: str = "response-1",
    provider_id: str | None = None,
    unknown_field: bool = False,
    model_label: str | None = None,
) -> bytes:
    result = bytearray()
    # #1 and #6 are enums, never token counters.
    result += _field_varint(1, model_enum)
    result += _field_varint(2, fresh)
    result += _field_varint(3, output)
    if cache_write is not None:
        result += _field_varint(4, cache_write)
    if cache_read is not None:
        result += _field_varint(5, cache_read)
    result += _field_varint(6, 4)
    result += _field_bytes(7, message_id.encode())
    result += _field_varint(9, reasoning)
    result += _field_varint(10, visible)
    result += _field_bytes(11, response_id.encode())
    if provider_id:
        result += _field_bytes(12, provider_id.encode())
    if unknown_field:
        result += _field_varint(99, 37)
    if model_label:
        result += _field_bytes(19, model_label.encode())
    return bytes(result)


def _retry(usage: bytes, field_number: int = 2) -> bytes:
    retry_info = _field_bytes(field_number, usage)
    return retry_info


def _step_metadata(usage: bytes, *, seconds: int | None = 1_750_000_000, retries=()) -> bytes:
    result = bytearray()
    if seconds is not None:
        stamp = _timestamp(seconds)
        result += _field_bytes(1, stamp)
        result += _field_bytes(8, stamp)
    result += _field_bytes(9, usage)
    for retry in retries:
        result += _field_bytes(28, retry)
    return bytes(result)


def _generation_metadata(usage: bytes, *, seconds: int | None = 1_750_000_000, retries=()) -> bytes:
    chat = bytearray()
    chat += _field_bytes(4, usage)
    if seconds is not None:
        generation_info = _field_bytes(4, _timestamp(seconds))
        chat += _field_bytes(9, generation_info)
    for retry in retries:
        chat += _field_bytes(17, retry)
    return _field_bytes(1, bytes(chat))


def _make_summary(root: Path, conversation_ids=()) -> None:
    root.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(root / "conversation_summaries.db")
    connection.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT)")
    connection.executemany(
        "INSERT INTO conversation_summaries(conversation_id, title) VALUES(?, ?)",
        [(conversation_id, "private title must never be selected") for conversation_id in conversation_ids],
    )
    connection.commit()
    connection.close()


def _make_trajectory(
    root: Path,
    conversation_id: str,
    *,
    steps=(),
    generations=(),
    wal: bool = False,
    trajectory_timestamp: int | None = None,
) -> Path:
    directory = root / "conversations"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{conversation_id}.db"
    connection = sqlite3.connect(path)
    if wal:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA wal_autocheckpoint=0")
    connection.execute("CREATE TABLE steps(idx INTEGER, metadata BLOB)")
    connection.execute("CREATE TABLE gen_metadata(idx INTEGER, data BLOB, size INTEGER)")
    connection.executemany("INSERT INTO steps(idx, metadata) VALUES(?, ?)", steps)
    connection.executemany(
        "INSERT INTO gen_metadata(idx, data, size) VALUES(?, ?, ?)",
        [(index, data, len(data)) for index, data in generations],
    )
    if trajectory_timestamp is not None:
        connection.execute("CREATE TABLE trajectory_metadata_blob(id INTEGER, data BLOB)")
        connection.execute(
            "INSERT INTO trajectory_metadata_blob(id, data) VALUES(?, ?)",
            (1, _field_bytes(2, _timestamp(trajectory_timestamp))),
        )
    connection.commit()
    return connection


class AntigravityCollectorTests(unittest.TestCase):
    cutoff = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def test_multi_store_copies_and_identity_bridge_merge_maxima(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            main_step = _usage(
                fresh=10,
                output=20,
                cache_write=4,
                cache_read=5,
                reasoning=5,
                visible=15,
                message_id="main-step-message",
                response_id="main-step-response",
                provider_id="bridge-main",
            )
            main_generation = _usage(
                fresh=12,
                output=23,
                cache_write=6,
                cache_read=7,
                reasoning=6,
                visible=17,
                message_id="main-generation-message",
                response_id="main-generation-response",
                provider_id="bridge-main",
            )
            retry_step = _usage(
                fresh=2,
                output=4,
                cache_write=0,
                cache_read=1,
                reasoning=1,
                visible=3,
                message_id="retry-step-message",
                response_id="bridge-retry",
            )
            retry_generation = _usage(
                fresh=3,
                output=6,
                cache_write=2,
                cache_read=2,
                reasoning=2,
                visible=4,
                message_id="retry-generation-message",
                response_id="bridge-retry",
            )

            roots = []
            for store in ("antigravity", "antigravity-cli"):
                root = base / store
                _make_summary(root, ("shared-conversation",))
                _make_trajectory(
                    root,
                    "shared-conversation",
                    steps=[(1, _step_metadata(main_step, retries=(_retry(retry_step),)))],
                    generations=[
                        (
                            1,
                            _generation_metadata(
                                main_generation,
                                retries=(_retry(retry_generation),),
                            ),
                        )
                    ],
                ).close()
                roots.append(root)

            result = collect(roots, self.cutoff)
            self.assertEqual(len(result.events), 2)
            main = next(event for event in result.events if event.fresh_input == 12)
            retry = next(event for event in result.events if event.fresh_input == 3)
            self.assertEqual(
                (main.fresh_input, main.cache_read, main.cache_write, main.output, main.reasoning),
                (12, 7, 6, 23, 6),
            )
            self.assertEqual(
                (retry.fresh_input, retry.cache_read, retry.cache_write, retry.output, retry.reasoning),
                (3, 2, 2, 6, 2),
            )
            self.assertEqual(result.stats["duplicate_events"], 6)
            self.assertEqual(result.stats["conflicting_identity_groups"], 0)
            self.assertTrue(all(event.key.startswith("antigravity:") for event in result.events))
            self.assertEqual(len({event.session_key for event in result.events}), 1)
            expected_sources = {
                hashlib.sha256(str((root / "conversations" / "shared-conversation.db").resolve()).encode()).hexdigest()
                for root in roots
            }
            for event in (main, retry):
                receipt = event.counter_receipt
                validate_receipt(event)
                self.assertEqual(receipt["schema"], "antigravity.protobuf.v1")
                self.assertEqual(
                    set(receipt),
                    {"schema", "source_refs", "observations", "source_timestamps", "timestamp_basis", "model_enum_ids", "provider_enum_ids", "field_presence"},
                )
                self.assertEqual(len(receipt["observations"]), 4)
                self.assertEqual(len(receipt["source_refs"]), 4)
                self.assertTrue(all(len(reference["source"]) == 64 for reference in receipt["source_refs"]))
                self.assertEqual({reference["source"] for reference in receipt["source_refs"]}, expected_sources)
                self.assertTrue(all(set(reference) == {"source", "kind", "index", "retry"} for reference in receipt["source_refs"]))
                self.assertTrue(
                    all(
                        set(observation)
                        == {"input", "cache_creation", "cache_read", "output_total", "visible_output", "reasoning"}
                        for observation in receipt["observations"]
                    )
                )
                self.assertTrue(all(reference["index"] >= 0 for reference in receipt["source_refs"]))
                self.assertTrue(all(reference["retry"] == (1 if event is retry else 0) for reference in receipt["source_refs"]))
                self.assertEqual(receipt["model_enum_ids"], [246])
                self.assertEqual(receipt["provider_enum_ids"], [4])

    def test_global_identity_deduplicates_equal_copies_but_excludes_conflicts(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            roots = []
            for store, conversation_id, response_id, fresh in (
                ("antigravity", "copy-a", "same-response", 10),
                ("antigravity-cli", "copy-b", "same-response", 10),
                ("antigravity-ide", "conflict-a", "conflict-response", 20),
                ("antigravity-backup", "conflict-b", "conflict-response", 99),
            ):
                root = base / store
                _make_trajectory(
                    root,
                    conversation_id,
                    steps=[
                        (
                            1,
                            _step_metadata(
                                _usage(
                                    fresh=fresh,
                                    response_id=response_id,
                                    message_id=f"message-{conversation_id}",
                                ),
                            ),
                        )
                    ],
                ).close()
                roots.append(root)
            result = collect(roots, self.cutoff)
            self.assertEqual(len(result.events), 1)
            self.assertEqual(result.events[0].fresh_input, 10)
            event = result.events[0]
            validate_receipt(event)
            expected_aliases = {
                hashlib.sha256(
                    ("antigravity-session:" + hashlib.sha256(
                        ("antigravity-session-id:" + conversation_id).encode()
                    ).hexdigest()).encode()
                ).hexdigest()
                for conversation_id in ("copy-a", "copy-b")
            }
            self.assertEqual(set(event.session_aliases), expected_aliases)
            self.assertEqual(event.session_key, min(expected_aliases))
            for alias in expected_aliases:
                accepted, counters = canonicalize([event], self.cutoff, excluded_sessions=[alias])
                self.assertEqual(accepted, [])
                self.assertEqual(counters["sessions_excluded"], 1)
            self.assertEqual(result.stats["conflicting_identity_groups"], 1)
            self.assertEqual(result.stats["conflicting_events_excluded"], 2)
            self.assertEqual(result.stats["duplicate_events"], 1)
            self.assertNotIn("conflict-response", json.dumps(result.stats))
            self.assertNotIn("conflict-response", " ".join(result.warnings))

    def test_distinct_source_timestamps_keep_identity_undated(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            first_root, second_root = base / "first", base / "second"
            first_time = int(datetime(2025, 12, 20, 10, tzinfo=timezone.utc).timestamp())
            second_time = int(datetime(2025, 12, 21, 10, tzinfo=timezone.utc).timestamp())
            _make_trajectory(
                first_root,
                "copy-one",
                steps=[(
                    1,
                    _step_metadata(
                        _usage(fresh=14, response_id="timestamp-shared", message_id="same-message"),
                        seconds=first_time,
                    ),
                )],
            ).close()
            _make_trajectory(
                second_root,
                "copy-two",
                generations=[(
                    1,
                    _generation_metadata(
                        _usage(fresh=14, response_id="timestamp-shared", message_id="same-message"),
                        seconds=second_time,
                    ),
                )],
            ).close()

            result = collect([first_root, second_root], self.cutoff)

            self.assertEqual(len(result.events), 1)
            event = result.events[0]
            self.assertIsNone(event.timestamp)
            self.assertEqual(result.stats["timestamp_conflict_events"], 1)
            self.assertIn("TIMESTAMP_CONFLICT:1", result.warnings)
            expected_times = {
                datetime.fromtimestamp(value, tz=timezone.utc).isoformat().replace("+00:00", "Z")
                for value in (first_time, second_time)
            }
            self.assertEqual(set(event.counter_receipt["source_timestamps"]), expected_times)
            validate_receipt(event)
            totals = summarize(result.events, "UTC")
            self.assertEqual(totals["daily"], [])
            self.assertEqual(totals["dated_totals"]["total"], 0)
            self.assertEqual(totals["undated_totals"]["total"], event.total)

    def test_empty_database_and_missing_root_are_distinct(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            empty_root = base / "antigravity"
            _make_summary(empty_root)
            missing_root = base / "missing-private-root"
            result = collect([empty_root, missing_root], self.cutoff)
            self.assertEqual(result.events, [])
            self.assertEqual(result.stats["errors"], 0)
            self.assertEqual(result.stats["source_inventory"]["indexed_conversations"], 0)
            self.assertEqual(result.stats["missing_sources"], ["configured_root_2"])
            self.assertNotIn(str(missing_root), json.dumps(result.stats))

    def test_non_sqlite_database_candidate_is_visible_without_a_read_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "antigravity"
            conversations = root / "conversations"
            conversations.mkdir(parents=True)
            (conversations / "unreadable-private-session.db").write_bytes(b"not a sqlite database")

            result = collect([root], self.cutoff)

            self.assertEqual(result.stats["errors"], 0)
            self.assertEqual(result.stats["source_inventory"]["non_sqlite_candidates"], 1)
            self.assertEqual(result.stats["warning_counts"]["NON_SQLITE_CANDIDATE"], 1)
            self.assertEqual(result.stats["failure_diagnostics"], [])
            serialized = json.dumps({"stats": result.stats, "warnings": result.warnings})
            self.assertNotIn("unreadable-private-session", serialized)
            self.assertNotIn(str(root), serialized)

    def test_candidate_inventory_separates_non_sqlite_and_empty_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "antigravity"
            root.mkdir()
            (root / "application-cache.db").write_bytes(b"not a sqlite store")
            (root / "new-empty.db").touch()

            result = collect([root], self.cutoff)

            inventory = result.stats["source_inventory"]
            self.assertEqual(inventory["sqlite_candidates"], 2)
            self.assertEqual(inventory["non_sqlite_candidates"], 1)
            self.assertEqual(inventory["empty_candidates"], 1)
            self.assertEqual(inventory["candidate_header:NON_SQLITE"], 1)
            self.assertEqual(inventory["candidate_header:EMPTY"], 1)
            self.assertEqual(result.stats["errors"], 0)
            self.assertEqual(result.stats["warning_counts"]["NON_SQLITE_CANDIDATE"], 1)
            self.assertEqual(result.stats["failure_diagnostics"], [])

    def test_recognized_sqlite_snapshot_failure_has_hashed_header_diagnostic(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "antigravity"
            root.mkdir()
            recognized = sqlite3.connect(root / "recognized-usage.db")
            recognized.execute("CREATE TABLE steps (idx INTEGER, metadata BLOB)")
            recognized.execute("CREATE TABLE gen_metadata (idx INTEGER, data BLOB)")
            recognized.commit()
            recognized.close()

            with patch(
                "tokenometer.collectors.antigravity._readonly_snapshot",
                side_effect=TimeoutError("private path must not escape"),
            ):
                result = collect([root], self.cutoff)

            self.assertEqual(result.stats["errors"], 1)
            inventory = result.stats["source_inventory"]
            self.assertEqual(inventory["sqlite_header_candidates"], 1)
            self.assertEqual(inventory.get("recovered_nonusage_timeout", 0), 0)
            diagnostic, = result.stats["failure_diagnostics"]
            self.assertEqual(diagnostic["kind"], "sqlite_candidate")
            self.assertEqual(diagnostic["header_class"], "SQLITE")
            self.assertEqual(diagnostic["error_class"], "SNAPSHOT_TIMEOUT")
            self.assertEqual(diagnostic["copy_probe_status"], "USAGE_SCHEMA_PRESENT")
            self.assertGreater(diagnostic["byte_size"], 0)
            self.assertRegex(diagnostic["source_ref"], r"^[0-9a-f]{64}$")
            serialized = json.dumps({"stats": result.stats, "warnings": result.warnings})
            self.assertNotIn("recognized.db", serialized)
            self.assertNotIn(str(root), serialized)

    def test_timeout_copy_can_classify_small_unrecognized_sqlite_candidate(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "antigravity"
            root.mkdir()
            connection = sqlite3.connect(root / "arbitrary-app-store.db")
            connection.execute("CREATE TABLE cache_items (key TEXT, value BLOB)")
            connection.execute("CREATE TABLE settings (name TEXT, value TEXT)")
            connection.commit()
            connection.close()

            with patch(
                "tokenometer.collectors.antigravity._readonly_snapshot",
                side_effect=TimeoutError("private path must not escape"),
            ):
                result = collect([root], self.cutoff)

            inventory = result.stats["source_inventory"]
            self.assertEqual(result.stats["errors"], 0)
            self.assertEqual(inventory["recovered_nonusage_timeout"], 1)
            self.assertEqual(inventory["unrecognized_databases"], 1)
            self.assertEqual(inventory["databases_read"], 1)
            diagnostic, = result.stats["failure_diagnostics"]
            self.assertEqual(diagnostic["error_class"], "SNAPSHOT_TIMEOUT")
            self.assertEqual(diagnostic["classification"], "RECOVERED_NONUSAGE")
            self.assertEqual(diagnostic["source_ref"], hashlib.sha256(
                str((root / "arbitrary-app-store.db").resolve()).encode()
            ).hexdigest())
            serialized = json.dumps({"stats": result.stats, "warnings": result.warnings})
            self.assertNotIn("arbitrary-app-store", serialized)
            self.assertNotIn(str(root), serialized)

    def test_timeout_copy_rejects_data_bearing_sqlite_sidecar(self):
        for suffix in ("-wal", "-shm", "-journal"):
            with self.subTest(sidecar=suffix), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary) / "antigravity"
                root.mkdir()
                database = root / "app-cache.db"
                connection = sqlite3.connect(database)
                connection.execute("CREATE TABLE cache_items (key TEXT, value BLOB)")
                connection.commit()
                connection.close()
                Path(str(database) + suffix).write_bytes(b"sidecar-data")

                with patch(
                    "tokenometer.collectors.antigravity._readonly_snapshot",
                    side_effect=TimeoutError("private path must not escape"),
                ):
                    result = collect([root], self.cutoff)

                self.assertEqual(result.stats["errors"], 1)
                diagnostic, = result.stats["failure_diagnostics"]
                self.assertEqual(diagnostic["error_class"], "SNAPSHOT_TIMEOUT")
                self.assertEqual(diagnostic["copy_probe_status"], "DATA_SIDECAR_PRESENT")
                self.assertEqual(result.stats["source_inventory"].get("recovered_nonusage_timeout", 0), 0)

    def test_timeout_copy_rejects_source_changed_during_validation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "antigravity"
            root.mkdir()
            database = root / "app-cache.db"
            connection = sqlite3.connect(database)
            connection.execute("CREATE TABLE cache_items (key TEXT, value BLOB)")
            connection.commit()
            connection.close()

            import tokenometer.collectors.antigravity as antigravity

            real_copyfile = antigravity.shutil.copyfile

            def copy_then_change(source, destination, *args, **kwargs):
                result = real_copyfile(source, destination, *args, **kwargs)
                if Path(source).resolve() == database.resolve():
                    with database.open("ab") as changed:
                        changed.write(b"x")
                return result

            with (
                patch(
                    "tokenometer.collectors.antigravity._readonly_snapshot",
                    side_effect=TimeoutError("private path must not escape"),
                ),
                patch("tokenometer.collectors.antigravity.shutil.copyfile", side_effect=copy_then_change),
            ):
                result = collect([root], self.cutoff)

            self.assertEqual(result.stats["errors"], 1)
            diagnostic, = result.stats["failure_diagnostics"]
            self.assertEqual(diagnostic["error_class"], "SNAPSHOT_TIMEOUT")
            self.assertEqual(diagnostic["copy_probe_status"], "SOURCE_CHANGED_OR_COPY_MISMATCH")
            self.assertEqual(result.stats["source_inventory"].get("recovered_nonusage_timeout", 0), 0)

    def test_snapshot_deadline_is_configurable_and_capped(self):
        with patch.dict(os.environ, {"TOKENOMETER_ANTIGRAVITY_SNAPSHOT_TIMEOUT_SECONDS": "12.5"}):
            configured = collect([], self.cutoff)
        with patch.dict(os.environ, {"TOKENOMETER_ANTIGRAVITY_SNAPSHOT_TIMEOUT_SECONDS": "999"}):
            capped_high = collect([], self.cutoff)
        with patch.dict(os.environ, {"TOKENOMETER_ANTIGRAVITY_SNAPSHOT_TIMEOUT_SECONDS": "0"}):
            capped_low = collect([], self.cutoff)

        self.assertEqual(configured.stats["snapshot_timeout_seconds"], 12.5)
        self.assertEqual(capped_high.stats["snapshot_timeout_seconds"], 30.0)
        self.assertEqual(capped_low.stats["snapshot_timeout_seconds"], 0.5)

    def test_cutoff_excludes_future_before_identity_dedup_and_keeps_undated(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            past_root, future_root, undated_root = (base / name for name in ("past", "future", "undated"))
            _make_trajectory(
                past_root,
                "past-session",
                steps=[
                    (
                        1,
                        _step_metadata(
                            _usage(fresh=10, response_id="cutoff-shared", message_id="past-message"),
                            seconds=1_700_000_000,
                        ),
                    )
                ],
            ).close()
            _make_trajectory(
                future_root,
                "future-session",
                steps=[
                    (
                        1,
                        _step_metadata(
                            _usage(fresh=99, response_id="cutoff-shared", message_id="future-message"),
                            seconds=1_800_000_000,
                        ),
                    )
                ],
            ).close()
            _make_trajectory(
                undated_root,
                "undated-session",
                steps=[
                    (
                        1,
                        _step_metadata(
                            _usage(response_id="undated-response", message_id="undated-message"),
                            seconds=None,
                        ),
                    )
                ],
            ).close()

            result = collect([past_root, future_root, undated_root], self.cutoff)
            self.assertEqual(len(result.events), 2)
            self.assertEqual(sorted(event.fresh_input for event in result.events), [10, 10])
            self.assertEqual(sum(event.timestamp is None for event in result.events), 1)
            self.assertEqual(result.stats["future_events"], 1)
            self.assertEqual(result.stats["undated_events"], 1)
            self.assertEqual(result.stats["conflicting_identity_groups"], 0)
            self.assertNotIn("event_diagnostics", result.stats)

    def test_trajectory_session_timestamp_is_only_a_fallback_availability_signal(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "antigravity"
            _make_trajectory(
                root,
                "session-only-time",
                steps=[
                    (
                        1,
                        _step_metadata(
                            _usage(response_id="session-time-response"),
                            seconds=None,
                        ),
                    )
                ],
                trajectory_timestamp=1_750_000_000,
            ).close()

            result = collect([root], self.cutoff)

            self.assertEqual(len(result.events), 1)
            self.assertIsNone(result.events[0].timestamp)
            self.assertEqual(result.stats["undated_events"], 1)
            self.assertEqual(result.stats["timestamp_fallback_available_events"], 1)
            receipt = result.events[0].counter_receipt
            self.assertEqual(receipt["timestamp_basis"], "unknown")
            self.assertEqual(receipt["schema"], "antigravity.protobuf.v1")
            self.assertEqual(receipt["observations"][0]["input"], 10)

    def test_chunked_backup_keeps_one_wal_view_across_writer_commit(self):
        # Start with a checkpointed WAL and more than one 256-page batch.
        # An unpinned reader restarts at page one after the first commit.
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "chunked.db"
            with closing(sqlite3.connect(path)) as writer:
                writer.execute("PRAGMA page_size=32768")
                writer.execute("PRAGMA journal_mode=WAL")
                writer.execute("CREATE TABLE records(v BLOB)")
                writer.executemany("INSERT INTO records VALUES(zeroblob(32000))", [()] * 409)
                writer.commit()
                writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                self.assertEqual(Path(str(path) + "-wal").stat().st_size, 0)
                pages = writer.execute("PRAGMA page_count").fetchone()[0]
                self.assertTrue(256 < pages <= 512)
                progress = []
                connect = sqlite3.connect

                class Reader(sqlite3.Connection):
                    def backup(self, target, **kwargs):
                        original = kwargs["progress"]

                        def step(status, remaining, total):
                            original(status, remaining, total)
                            progress.append((status, remaining, total))
                            if len(progress) == 1:
                                writer.execute("UPDATE records SET v=x'01' WHERE rowid=1")
                                writer.commit()

                        kwargs["progress"] = step
                        return super().backup(target, **kwargs)

                def instrument(database, **kwargs):
                    if database != ":memory:":
                        kwargs["factory"] = Reader
                    return connect(database, **kwargs)

                with patch("sqlite3.connect", side_effect=instrument), closing(_readonly_snapshot(path)) as snapshot:
                    self.assertEqual(progress, [(sqlite3.SQLITE_OK, pages - 256, pages),
                                                (sqlite3.SQLITE_DONE, 0, pages)])
                    self.assertEqual(snapshot.execute("SELECT length(v) FROM records WHERE rowid=1").fetchone()[0], 32000)
                self.assertEqual(writer.execute("SELECT length(v) FROM records WHERE rowid=1").fetchone()[0], 1)

    def test_rollback_lock_retries_only_within_the_snapshot_deadline(self):
        for release, budget in ((1.10, 5.0), (1.30, 0.5)):
            with self.subTest(budget=budget), tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / "locked.db"
                with closing(sqlite3.connect(path)) as writer:
                    writer.execute("PRAGMA journal_mode=DELETE")
                    writer.execute("CREATE TABLE records(v)")
                    writer.execute("BEGIN EXCLUSIVE")
                    clock = Mock()
                    clock.monotonic.return_value = 0.0

                    def advance(delay):
                        self.assertGreater(delay, 0)
                        self.assertLessEqual(delay, 0.025)
                        clock.monotonic.return_value += delay
                        self.assertLessEqual(clock.monotonic.return_value, budget)
                        if clock.monotonic.return_value >= release:
                            writer.rollback()

                    clock.sleep.side_effect = advance
                    with patch("tokenometer.collectors.antigravity.time", clock), patch.dict(
                        os.environ, {"TOKENOMETER_ANTIGRAVITY_SNAPSHOT_TIMEOUT_SECONDS": str(budget)}
                    ):
                        if release < budget:
                            with closing(_readonly_snapshot(path)) as snapshot:
                                self.assertEqual(snapshot.execute("SELECT count(*) FROM records").fetchone()[0], 0)
                            self.assertGreaterEqual(clock.monotonic.return_value, release)
                        else:
                            with self.assertRaises(TimeoutError):
                                _readonly_snapshot(path)
                            self.assertEqual(clock.monotonic.return_value, budget)
                            self.assertTrue(writer.in_transaction)

    def test_snapshot_failures_release_both_connections(self):
        for failure in ("schema", "deadline", "destination"):
            with self.subTest(failure=failure):
                reader, target, clock = Mock(), Mock(), Mock()
                clock.monotonic.return_value = 0
                if failure == "schema":
                    reader.execute.return_value.fetchone.side_effect = sqlite3.OperationalError("schema")
                elif failure == "deadline":
                    def delayed_backup(dest, **kw):
                        clock.monotonic.return_value = 1000
                        kw["progress"](0, 155, 411)
                    reader.backup.side_effect = delayed_backup
                else:
                    target.execute.side_effect = sqlite3.OperationalError("destination")

                def connect(database, **kwargs):
                    return target if database == ":memory:" else reader

                with patch("sqlite3.connect", side_effect=connect), patch(
                    "tokenometer.collectors.antigravity.time", clock
                ), self.assertRaises(TimeoutError if failure == "deadline" else sqlite3.OperationalError):
                    _readonly_snapshot(Path("fixture.db"))
                reader.close.assert_called_once_with()
                target.close.assert_called_once_with()

    def test_wal_snapshot_is_readonly_and_cache_argument_never_stales(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            root = base / "antigravity"
            writer = _make_trajectory(
                root,
                "wal-session",
                steps=[(1, _step_metadata(_usage(fresh=10, response_id="wal-response")))],
                wal=True,
            )
            db_path = root / "conversations" / "wal-session.db"
            wal_path = Path(str(db_path) + "-wal")
            self.assertTrue(wal_path.exists())
            before_main = (db_path.stat().st_mtime_ns, hashlib.sha256(db_path.read_bytes()).hexdigest())
            before_wal_size = wal_path.stat().st_size
            cache = base / "private-cache.sqlite"

            first = collect([root], self.cutoff, cache=cache)
            self.assertEqual(first.events[0].fresh_input, 10)
            self.assertFalse(cache.exists())
            writer.execute(
                "UPDATE steps SET metadata=? WHERE idx=1",
                (_step_metadata(_usage(fresh=15, response_id="wal-response")),),
            )
            writer.commit()
            second = collect([root], self.cutoff, cache=cache)

            self.assertEqual(second.events[0].fresh_input, 15)
            self.assertEqual(
                (db_path.stat().st_mtime_ns, hashlib.sha256(db_path.read_bytes()).hexdigest()),
                before_main,
            )
            self.assertTrue(wal_path.exists())
            self.assertGreaterEqual(wal_path.stat().st_size, before_wal_size)
            self.assertEqual(second.stats["cache_used"], 0)
            self.assertEqual(second.stats["cache_ignored"], 1)
            writer.close()

    def test_enum_defaults_unknown_fields_and_model_allowlist_are_reported_safely(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "antigravity"
            usage = _usage(
                fresh=7,
                output=20,
                cache_write=None,
                cache_read=0,
                reasoning=5,
                visible=15,
                model_enum=99999,
                response_id="private-response-id",
                unknown_field=True,
                model_label="private-unreviewed-model-name",
            )
            _make_trajectory(
                root,
                "private-conversation-id",
                steps=[(1, _step_metadata(usage))],
            ).close()

            result = collect([root], self.cutoff)
            event = result.events[0]
            self.assertEqual((event.fresh_input, event.cache_read, event.cache_write), (7, 0, 0))
            self.assertEqual(event.output, 20)
            self.assertEqual(event.reasoning, 5)
            self.assertIsNone(event.model)
            self.assertGreaterEqual(result.stats["defaulted_counter_fields"], 1)
            self.assertGreaterEqual(result.stats["unknown_proto_fields"], 1)
            receipt = event.counter_receipt
            self.assertEqual(receipt["schema"], "antigravity.protobuf.v1")
            self.assertEqual(receipt["observations"][0]["output_total"], 20)
            self.assertEqual(receipt["observations"][0]["reasoning"], 5)
            self.assertIsNone(receipt["observations"][0]["cache_creation"])
            self.assertEqual(receipt["field_presence"]["cache_creation"], 0)
            self.assertEqual(receipt["model_enum_ids"], [99999])
            self.assertEqual(receipt["provider_enum_ids"], [4])
            serialized = json.dumps({"events": [event.to_dict()], "stats": result.stats, "warnings": result.warnings})
            for secretish in ("private-response-id", "private-conversation-id", "private-unreviewed-model-name"):
                self.assertNotIn(secretish, serialized)
            self.assertTrue(all(warning.isascii() for warning in result.warnings))

    def test_malformed_protobuf_and_schema_drift_are_counted_without_raw_errors(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "antigravity"
            connection = _make_trajectory(
                root,
                "malformed-session",
                steps=[
                    (1, b"\x00"),
                    # #2 is a token field, so a length-delimited value is schema drift.
                    (
                        2,
                        _step_metadata(
                            _field_bytes(2, b"not-a-varint")
                            + _field_varint(3, 20)
                            + _field_bytes(11, b"wrong-wire-response")
                        ),
                    ),
                    (3, _step_metadata(_usage(response_id="valid-response"))),
                ],
            )
            connection.execute("CREATE TABLE transcript(secret TEXT)")
            connection.execute("INSERT INTO transcript(secret) VALUES('never read')")
            connection.commit()
            connection.close()

            result = collect([root], self.cutoff)
            self.assertEqual(len(result.events), 1)
            self.assertEqual(result.stats["malformed_records"], 2)
            self.assertEqual(result.stats["errors"], 2)
            self.assertEqual(result.stats["warning_counts"]["MALFORMED_PROTO_RECORD"], 2)
            serialized = json.dumps({"stats": result.stats, "warnings": result.warnings})
            self.assertNotIn("never read", serialized)
            self.assertNotIn("transcript", serialized)
            diagnostics = result.stats["failure_diagnostics"]
            self.assertEqual(
                {item["error_code"] for item in diagnostics},
                {"INVALID_FIELD_NUMBER", "USAGE_COUNTER_WRONG_WIRE_TYPE"},
            )
            self.assertEqual({item["kind"] for item in diagnostics}, {"steps"})
            self.assertTrue(all(item["byte_size"] > 0 for item in diagnostics))
            self.assertTrue(all(len(item["source_ref"]) == 64 for item in diagnostics))

    def test_large_valid_generation_record_above_previous_limit_is_collected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "antigravity"
            usage = _usage(
                fresh=23,
                output=31,
                cache_write=7,
                cache_read=5,
                response_id="large-record-response",
            )
            chat = (
                _field_bytes(4, usage)
                + _field_bytes(9, _field_bytes(4, _timestamp(1_750_000_000)))
                + _field_bytes(99, b"x" * (4 * 1024 * 1024 + 1))
            )
            generation = _field_bytes(1, chat)
            self.assertGreater(len(generation), 4 * 1024 * 1024)
            _make_trajectory(root, "large-record-session", generations=[(1, generation)]).close()

            result = collect([root], self.cutoff)

            self.assertEqual(len(result.events), 1)
            event = result.events[0]
            self.assertEqual(event.fresh_input, 23)
            self.assertEqual(event.cache_read, 5)
            self.assertEqual(event.cache_write, 7)
            self.assertEqual(event.output, 31)
            self.assertEqual(result.stats["malformed_records"], 0)
            validate_receipt(event)

    def test_large_generation_chat_collects_ordinary_usage_and_retry_once(self):
        main = _usage(fresh=23, output=31, response_id="large-main")
        retry = _usage(fresh=5, output=20, message_id="retry", response_id="large-retry")
        chat = (_field_bytes(2, b"x" * (512 * 1024)) * 33
                + _field_bytes(4, main) + _field_bytes(17, _retry(retry))
                + _field_bytes(9, _field_bytes(4, _timestamp(1_750_000_000))))
        data = _field_bytes(1, chat)
        self.assertGreater(len(chat), 16 * 1024 * 1024)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "antigravity"
            db = _make_trajectory(root, "large-chat", generations=[(27, data)])
            try:
                unsupported = collect([root], self.cutoff)
                self.assertEqual(unsupported.events, [])
                self.assertEqual(unsupported.stats["source_records"], 2)
                self.assertEqual(unsupported.stats["malformed_records"], 0)
                self.assertEqual(unsupported.stats["warning_counts"], {"LARGE_GENERATION_UNCORROBORATED": 2})
                self.assertEqual(unsupported.stats["errors"], 2)
                self.assertEqual({d["retry"] for d in unsupported.stats["failure_diagnostics"]}, {0, 1})
                db.execute("INSERT INTO steps VALUES(?, ?)", (12, _step_metadata(main, retries=[_retry(retry)])))
                db.commit()
            finally:
                db.close()
            result = collect([root], self.cutoff)
            self.assertEqual(result.stats["errors"], 0)
            self.assertEqual(result.stats["duplicate_events"], 2)
            self.assertEqual(sorted(e.fresh_input for e in result.events), [5, 23])
            for event in result.events:
                validate_receipt(event)
                self.assertIsNotNone(event.timestamp)
                self.assertNotIn("x" * 100, json.dumps(event.to_dict()))

    def test_large_generation_preserves_identity_across_verified_captures(self):
        from tokenometer.capture import persist_verified_run
        from tokenometer.collectors import antigravity as ag
        from tokenometer.ledger import ledger_snapshot
        from tokenometer.pipeline import refresh

        # Scale the wire limits down to exercise both releases on identical bytes.
        for stable in (True, False):
            with self.subTest(stable=stable), tempfile.TemporaryDirectory() as temporary:
                base = Path(temporary)
                source = base / "source"
                runs = base / "runs"
                ledger = base / "ledger" / "usage.sqlite3"
                output = base / "aggregate.json"
                strong = _usage(fresh=7, cache_write=None, cache_read=0)
                weak = strong.removesuffix(_field_bytes(11, b"response-1"))
                generation = _field_bytes(2, b"x" * 256) + _generation_metadata(strong)
                _make_trajectory(source, "session", steps=[(12, _step_metadata(strong if stable else weak))],
                                 generations=[(27, generation)]).close()
                with patch.object(ag, "_PROTO_LIMIT", 256):
                    with patch.object(ag, "_GENERATION_LIMIT", 256):
                        prior = collect([source], self.cutoff)
                    current = collect([source], self.cutoff)
                    # A later read might see only copies of the large row. They
                    # cannot vouch for each other against a retained ledger.
                    copies = [base / "copy-a", base / "copy-b"]
                    for root in copies:
                        _make_trajectory(root, "session", generations=[(27, generation)]).close()
                    unsupported = collect(copies, self.cutoff)
                self.assertEqual(unsupported.events, [])
                self.assertEqual(unsupported.stats["quarantined_generation_observations"], 2)
                self.assertEqual(unsupported.stats["quarantined_generation_groups"], 1)
                self.assertEqual(prior.stats["malformed_records"], 1)
                self.assertEqual(current.stats["malformed_records"], 0)
                old, = prior.events
                new, = current.events
                self.assertEqual(new.key, old.key)
                self.assertEqual(len(new.counter_receipt["observations"]), 2 if stable else 1)
                if not stable:
                    self.assertEqual(new.to_dict(), old.to_dict())
                    self.assertEqual(current.stats["failure_diagnostics"][0]["error_code"],
                                     "LARGE_GENERATION_EVIDENCE_MISMATCH")
                for result in (prior, current, unsupported):
                    events, stats = canonicalize(result.events, self.cutoff)
                    run, checked = persist_verified_run(
                        runs, events, {"antigravity": result}, self.cutoff, None, "UTC",
                        "2026-01-01T00:00:00Z",
                        {"antigravity": copies if result is unsupported else [source]}, stats,
                    )
                    expected = "complete" if result is current and stable else "partial"
                    self.assertEqual(checked["execution_status"], expected)
                    with patch("tokenometer.pipeline.collect_capture", side_effect=AssertionError):
                        for _ in range(2):
                            summary = refresh({"timezone": "UTC"}, runs, ledger, output, from_runs=[run])
                            self.assertEqual(summary["summary"]["total_tokens"], 27)
                            self.assertEqual(json.loads(output.read_text())["totals"]["total"], 27)
                quality = ledger_snapshot(ledger, timezone="UTC")["quality"]
                self.assertEqual((quality["trusted_events"], quality["conflicted_events"]), (1, 0))

    def test_large_generation_quarantines_only_ambiguous_evidence(self):
        from tokenometer.collectors import antigravity as ag

        step = _step_metadata(_usage(cache_write=None))
        other = _step_metadata(_usage(message_id="other", response_id="other"))
        # Preserve both original components, including raw nulls, if a new
        # observation changes a fact, adds an alias or bridges the two roots.
        for change in (
            {"fresh": 11}, {"fresh": 9}, {"cache_write": 0}, {"model_enum": 999},
            {"message_id": "extra"}, {"message_id": "other"}, {"provider_id": "extra"},
            {"seconds": None}, {"seconds": 1_750_000_001}, {"visible": 14},
        ):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temporary:
                roots = [Path(temporary) / name for name in ("left", "right")]
                params = {"cache_write": None, **change}
                seconds = params.pop("seconds", 1_750_000_000)
                data = _field_bytes(2, b"x" * 256) + _generation_metadata(_usage(**params), seconds=seconds)
                _make_trajectory(roots[0], "one", steps=[(1, step)], generations=[(2, data)]).close()
                _make_trajectory(roots[1], "two", steps=[(1, other)]).close()
                with patch.object(ag, "_PROTO_LIMIT", 256):
                    with patch.object(ag, "_GENERATION_LIMIT", 256):
                        old = collect(roots, self.cutoff)
                    new = collect(roots[::-1], self.cutoff)
                self.assertEqual({e.key: e.to_dict() for e in new.events},
                                 {e.key: e.to_dict() for e in old.events})
                self.assertEqual(new.stats["errors"], 1)
                self.assertEqual(new.stats["warning_counts"], {"LARGE_GENERATION_EVIDENCE_MISMATCH": 1})

    def test_large_generation_cannot_rely_on_reused_row_alone(self):
        from tokenometer.collectors import antigravity as ag

        # Same session, row, timestamp and total, but disjoint identifiers.
        prior = _generation_metadata(_usage())
        changed = _generation_metadata(_usage(message_id="different", response_id="different"))
        data = _field_bytes(2, b"x" * 256) + changed
        with tempfile.TemporaryDirectory() as temporary, patch.object(ag, "_PROTO_LIMIT", 256):
            roots = [Path(temporary) / name for name in ("left", "right")]
            for root, envelope in zip(roots, (prior, data)):
                _make_trajectory(root, "session", generations=[(7, envelope)]).close()
            old = collect(roots[:1], self.cutoff)
            new = collect(roots, self.cutoff)
            self.assertEqual(new.events, old.events)
            self.assertEqual(new.stats["warning_counts"], {"LARGE_GENERATION_EVIDENCE_MISMATCH": 1})

    def test_large_generation_requires_id_and_checks_retry_independently(self):
        from tokenometer.collectors import antigravity as ag

        unknown = _usage(message_id="", response_id="")
        data = _field_bytes(2, b"x" * 256) + _generation_metadata(_usage(), retries=[_retry(unknown)])
        with tempfile.TemporaryDirectory() as temporary, patch.object(ag, "_PROTO_LIMIT", 256):
            root = Path(temporary)
            _make_trajectory(root, "session", steps=[(1, _step_metadata(_usage()))],
                             generations=[(1, data)]).close()
            new = collect([root], self.cutoff)
            event, = new.events
            validate_receipt(event)
            self.assertEqual([r["retry"] for r in event.counter_receipt["source_refs"]], [0, 0])
            self.assertEqual(new.stats["warning_counts"], {"LARGE_GENERATION_IDENTITY_MISSING": 1})
            self.assertEqual(new.stats["errors"], 1)

    def test_large_undated_retry_preserves_one_dated_step_and_all_raw_receipts(self):
        from tokenometer.collectors import antigravity as ag

        usage = _usage(cache_write=None)
        step = _step_metadata(usage)
        info = _field_bytes(9, _field_varint(7, 42))  # No time field.
        chat = _field_bytes(4, usage) + info + _field_bytes(17, _retry(usage))
        data = _field_bytes(2, b"x" * 256) + _field_bytes(1, chat)
        with tempfile.TemporaryDirectory() as temporary, patch.object(ag, "_PROTO_LIMIT", 256):
            root = Path(temporary)
            _make_trajectory(root, "session", steps=[(13, step)], generations=[(7, data)]).close()
            with patch.object(ag, "_GENERATION_LIMIT", 256):
                old = collect([root], self.cutoff)
            new = collect([root], self.cutoff)
            original, = old.events
            event, = new.events
            validate_receipt(event)
            self.assertEqual(old.stats["errors"], 1)
            self.assertEqual(new.stats["errors"], 0)
            self.assertEqual(new.stats.get("timestamp_parse_errors", 0), 0)
            for attr in ("key", "timestamp", "model", "session_key", "session_aliases",
                         "fresh_input", "cache_read", "cache_write", "output", "reasoning"):
                self.assertEqual(getattr(event, attr), getattr(original, attr))
            self.assertIsNotNone(event.timestamp)
            receipt = event.counter_receipt
            self.assertEqual(receipt["timestamp_basis"], "merged_source_metadata")
            self.assertEqual(receipt["source_timestamps"], [None, None, event.timestamp])
            self.assertEqual([x["retry"] for x in receipt["source_refs"]], [0, 1, 0])
            self.assertTrue(all(x["cache_creation"] is None for x in receipt["observations"]))

    def test_large_undated_retries_need_local_dated_evidence_and_unambiguous_ids(self):
        from tokenometer.collectors import antigravity as ag

        for case in ("time", "invalid", "wire", "counter", "retry", "missing-id",
                     "other-db", "undated-step", "extra-step", "other-chat", "different-row"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temporary:
                usage = _usage(cache_write=None, message_id="" if case == "missing-id" else "message-1")
                step = _step_metadata(usage, seconds=None if case == "undated-step" else 1_750_000_000)
                retry = _retry(_usage(cache_write=0) if case == "counter" else usage)
                if case == "retry":
                    retry += _retry(usage)
                chat = _field_bytes(4, usage)
                if case in ("time", "invalid", "wire"):
                    stamp = (_field_varint(4, 9) if case == "wire"
                             else _field_bytes(4, _timestamp(0 if case == "invalid" else 1_750_000_100)))
                    chat += _field_bytes(9, stamp)
                prefix = _field_bytes(2, b"x" * 256)
                part = _field_bytes(17, retry)
                if case == "other-chat":
                    data = prefix + _field_bytes(1, chat) + _field_bytes(1, part)
                else:
                    data = prefix + _field_bytes(1, chat + part)
                roots = [Path(temporary) / "base"]
                steps = [(13, step)] + ([(14, step)] if case == "extra-step" else [])
                generations = [(7, data)] + ([(8, data)] if case == "different-row" else [])
                if case == "other-db":
                    roots.append(Path(temporary) / "copy")
                    _make_trajectory(roots[1], "session", generations=generations).close()
                    generations = []
                _make_trajectory(roots[0], "session", steps=steps, generations=generations).close()
                with patch.object(ag, "_PROTO_LIMIT", 256):
                    with patch.object(ag, "_GENERATION_LIMIT", 256):
                        old = collect(roots, self.cutoff)
                    new = collect(roots, self.cutoff)
                self.assertEqual(new.events, old.events)
                self.assertEqual(new.stats["quarantined_generation_groups"], 1)

    def test_repeated_sql_indices_do_not_join_two_undated_chats(self):
        from tokenometer.collectors import antigravity as ag

        usage = _usage()
        prefix = _field_bytes(2, b"x" * 256)
        main = prefix + _field_bytes(1, _field_bytes(4, usage))
        retry = prefix + _field_bytes(1, _field_bytes(17, _retry(usage)))
        for first, second in ((7, 7), (-1, 0), (7, 8)):
            with self.subTest(indices=(first, second)), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                _make_trajectory(root, "session", steps=[(1, _step_metadata(usage))],
                                 generations=[(first, main), (second, retry)]).close()
                with patch.object(ag, "_PROTO_LIMIT", 256):
                    new = collect([root], self.cutoff)
                self.assertEqual(new.stats["errors"], 1)
                event, = new.events
                validate_receipt(event)
                self.assertEqual(len(event.counter_receipt["observations"]), 1)

    def test_large_generation_preserves_limits_and_rejects_malformed_tail(self):
        from tokenometer.collectors import antigravity as ag

        def parse(blob):
            return ag._parse_generation_blob(
                blob, conversation_hash="a" * 64, database_hash="b" * 64,
                row_index=27, trajectory_timestamp=None, scan=ag._Scan(),
            )

        pad = _field_bytes(2, b"x" * (512 * 1024)) * 33
        with self.assertRaisesRegex(ag._ProtoError, "blob too large"):
            ag._decode_fields(pad)
        with self.assertRaisesRegex(ag._ProtoError, "blob too large"):
            parse(b"x" * (24 * 1024 * 1024 + 1))
        with self.assertRaisesRegex(ag._ProtoError, "truncated length-delimited"):
            parse(_field_bytes(1, _field_bytes(4, b"x" * (16 * 1024 * 1024 + 1))))
        with self.assertRaisesRegex(ag._ProtoError, "truncated length-delimited"):
            parse(_field_bytes(1, pad + _field_bytes(4, _usage()) + b"\x12\x03x"))
        with self.assertRaisesRegex(ag._ProtoError, "wrong wire type"):
            parse(_field_bytes(1, pad + _field_varint(4, 1)))
        with self.assertRaisesRegex(ag._ProtoError, "too many"):
            parse(_field_bytes(1, pad + _field_varint(2, 1) * 65537))

    def test_discovery_deduplicates_profiles_and_excludes_browser_profile(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            (home / ".gemini" / "antigravity").mkdir(parents=True)
            (home / ".gemini" / "antigravity-cli").mkdir(parents=True)
            (home / ".gemini" / "antigravity-browser-profile").mkdir(parents=True)
            (home / ".gemini" / "profiles" / "profile-a" / "antigravity").mkdir(parents=True)
            (home / ".gemini" / "accounts" / "account-b" / ".gemini" / "antigravity-cli").mkdir(parents=True)
            app_root = home / "Library" / "Application Support" / "Antigravity"
            (app_root / "User" / "globalStorage").mkdir(parents=True)
            (app_root / "User" / "profiles" / "profile-b" / "globalStorage").mkdir(parents=True)

            roots = discover_roots(home)
            resolved = [path.resolve() for path in roots]
            self.assertEqual(len(resolved), len(set(resolved)))
            self.assertIn((home / ".gemini" / "antigravity").resolve(), resolved)
            self.assertIn((home / ".gemini" / "antigravity-cli").resolve(), resolved)
            self.assertIn((home / ".gemini" / "profiles" / "profile-a" / "antigravity").resolve(), resolved)
            self.assertIn((home / ".gemini" / "accounts" / "account-b" / ".gemini" / "antigravity-cli").resolve(), resolved)
            self.assertNotIn((home / ".gemini" / "antigravity-browser-profile").resolve(), resolved)
            self.assertIn((app_root / "User" / "profiles" / "profile-b" / "globalStorage").resolve(), resolved)


if __name__ == "__main__":
    unittest.main()
