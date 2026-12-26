"""Private host checkpoints, full-snapshot identity and fail-closed migration."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from tokenometer import ledger
from tokenometer.models import digest
from tokenometer.source_coverage import Source, Checkpoint, admission
from tests.test_ledger import CUTOFF, event, antigravity_event, make_run


class SourceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db = self.root / 'private' / 'db.sqlite'
        self.mac = Source('laptop', 'codex', digest('/example/a'))
        self.nas = Source('storage', 'codex', digest('/example/a'))
        self.other = Source('laptop', 'codex', digest('/example/b'))
        self.ag = Source('laptop', 'antigravity', digest('/example/a'))
        clock = patch('tokenometer.capture.datetime', wraps=datetime)
        clock.start().now.return_value = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)
        self.addCleanup(clock.stop)
        self.as_of = '2026-11-02T00:00:00Z'

    def inventory(self, provider, roots=1):
        if provider == 'codex':
            return dict(roots_supplied=roots, files_read=roots, files_discovered=roots,
                        missing_sources=0, source_inventory=dict(roots_supplied=roots,
                        jsonl_files_read=roots, jsonl_files_discovered=roots, missing_sources=0))
        return dict(metadata_incomplete=1, missing_sources=[], source_inventory=dict(
            roots_supplied=roots, roots_present=roots, roots_missing=0, roots_with_candidates=roots,
            databases_read=roots, sqlite_candidates=roots))

    def run_for(self, source, events, **kwargs):
        kwargs.setdefault('provider_stats', {source.provider: self.inventory(source.provider)})
        return make_run(self.root / 'runs', events, providers=(source.provider,),
                        source_path='/example/b' if source == self.other else '/example/a', **kwargs)

    def bind(self, source, seq, run, received=None):
        info = ledger._prepare_run(run)
        return {info['run_id']: [Checkpoint(source, seq, received or info['completed_at'])]}

    def ingest(self, source, seq, events, **kwargs):
        run = self.run_for(source, events, **kwargs)
        ledger.ingest_runs(self.db, [run], source_checkpoints=self.bind(source, seq, run))
        return run

    def requirements(self, required, through=CUTOFF, offline=()):
        return dict(required=required, as_of=self.as_of, through=through.isoformat(), offline_hosts=offline)

    def paired_rows(self):
        from tests.test_codex import meta, modern, legacy, usage
        values = list(usage().values())
        return [meta('session'), modern('a'),
                legacy('2026-10-20T00:00:01Z', 2, values, values),
                modern('b', timestamp='2026-10-20T00:00:02Z'),
                legacy('2026-10-20T00:00:03Z', 4, [2*x for x in values], values)]

    def collect_rows(self, rows):
        from tests.test_codex import collect, write_jsonl
        write_jsonl(self.root / 'sessions' / 'a.jsonl', rows)
        return collect([self.root], CUTOFF)

    def paired_run(self, result, omit=False):
        from tokenometer.capture import canonicalize, persist_run
        cutoff = CUTOFF
        rows, reconciliation = canonicalize(result.events, cutoff)
        return persist_run(self.root / 'runs', rows[:1] if omit else rows,
                           {'codex': result}, cutoff, None, 'UTC', cutoff.isoformat(),
                           {'codex': [Path('/example/a')]}, reconciliation)

    def test_ordered_pairs_only_qualify_delivery(self):
        result = self.collect_rows(self.paired_rows())
        self.assertEqual(result.stats['ordered_response_snapshot_pairs'], 2)
        self.assertEqual(len(result.events), 2)
        self.assertEqual(result.warnings, ['codex_legacy_modern_overlap'])
        run = self.paired_run(result)
        ledger.ingest_runs(self.db, [run], source_checkpoints=self.bind(self.mac, 1, run))
        req = self.requirements({self.mac: 1})
        self.assertTrue(admission(self.db, **req)['eligible'])
        snapshot = ledger.ledger_snapshot(self.db, source_requirements=req)
        self.assertEqual(snapshot['providers']['codex']['coverage_status'], 'partial')
        self.assertEqual(snapshot['summary']['totals']['total'], 28)

    def test_partial_or_ambiguous_pairs_never_attest(self):
        for reason, mutate in {
            'missing': lambda r: r.pop(),
            'reused response': lambda r: r[3]['payload'].update(response_id='a'),
            'nested response': lambda r: r[1].update(response_id='b'),
            'nested session': lambda r: r[0].update(session_id='other'),
            'extra last only': lambda r: r.insert(2, {'type': 'event_msg', 'payload': {
                'type': 'token_count', 'info': {'last_token_usage': r[1]['payload']['usage']}}}),
            'unknown response': lambda r: r[3]['payload'].pop('response_id'),
            'metadata': lambda r: r.insert(3, r[0]),
            'owner': lambda r: r[2]['payload'].update(thread_id='other'),
            'child': lambda r: r[0]['payload'].update(parent_id='other'),
            'late': lambda r: r[2].update(timestamp=r[-1]['timestamp']),
            'order': lambda r: r.insert(3, r.pop(2)),
            'vector': lambda r: r[1]['payload']['usage'].update(reasoning_output_tokens=2),
            'baseline': lambda r: r[4]['payload']['info']['total_token_usage'].update(input_tokens=21),
        }.items():
            with self.subTest(reason=reason):
                rows = self.paired_rows()
                mutate(rows)
                result = self.collect_rows(rows)
                self.assertNotIn('ordered_response_snapshot_pairs', result.stats)

    def test_historical_and_inconsistent_diagnostics_stay_held(self):
        from tokenometer.source_coverage import _codex_transport
        result = self.collect_rows(self.paired_rows())
        collection = ledger._prepare_run(self.paired_run(result))['collection']
        self.assertTrue(_codex_transport(result.stats, result.warnings, collection))
        shortened = ledger._prepare_run(self.paired_run(result, omit=True))['collection']
        self.assertFalse(_codex_transport(result.stats, result.warnings, shortened))
        for name in collection['reconciliation']:
            changed = dict(collection, reconciliation={**collection['reconciliation'], name: 1})
            self.assertFalse(_codex_transport(result.stats, result.warnings, changed))
        for key, value in [('ordered_response_snapshot_pairs', None), ('events', 1),
                           ('legacy_resets', 1), ('legacy_future_snapshots', 1),
                           ('ordered_response_snapshot_pairs', True)]:
            stats = dict(result.stats)
            if value is None:
                del stats[key]
            else:
                stats[key] = value
            self.assertFalse(_codex_transport(stats, result.warnings, collection))
        self.assertFalse(_codex_transport(result.stats, result.warnings + ['other'], collection))
        self.assertFalse(_codex_transport(result.stats, [], collection))

    def test_complete_delivery_keeps_partial_antigravity_quality(self):
        run = make_run(self.root / 'runs', [event(), antigravity_event('entry', ['2026-10-20T15:00:00Z'])],
                       providers=('codex', 'antigravity'), source_path='/example/a',
                       provider_stats={p: self.inventory(p) for p in ('codex', 'antigravity')})
        bound = self.bind(self.mac, 1, run)
        key = next(iter(bound))
        bound[key] += self.bind(self.ag, 1, run)[key]
        ledger.ingest_runs(self.db, [run], source_checkpoints=bound)
        req = self.requirements({self.mac: 1, self.ag: 1})
        self.assertTrue(admission(self.db, **req)['eligible'])
        snapshot = ledger.ledger_snapshot(self.db, source_requirements=req)
        self.assertEqual(snapshot['providers']['antigravity']['coverage_status'], 'partial')
        self.assertEqual(snapshot['providers']['codex']['coverage_status'], 'qualified')

    def test_incomplete_or_contradictory_inventory_holds(self):
        for seq, stats in enumerate(({}, dict(self.inventory('codex'), files_discovered=2),
                                     self.inventory('codex', 2)), 1):
            self.ingest(self.mac, seq, [event()], provider_stats={'codex': stats})
            self.assertIn('incomplete source', admission(self.db, **self.requirements({self.mac: seq}))['gaps'])

    def test_agent_success_on_other_host_does_not_mask_failed_read(self):
        from tokenometer import agents
        from tests.test_agents import envelope, record
        for source, seq, offset, status in [(self.mac, 1, 0, 'complete'), (self.mac, 2, 1, 'partial'),
                                             (self.nas, 1, 2, 'complete')]:
            run = self.ingest(source, seq, [event()], cutoff=CUTOFF+timedelta(hours=offset))
            rid = next(iter(self.bind(source, seq, run)))
            stamp = (CUTOFF+timedelta(hours=offset)).isoformat().replace('+00:00', 'Z')
            with closing(sqlite3.connect(self.db)) as db, db:
                agents.ingest(db, rid, envelope(status, [record('child', 'parent')] if offset == 0 else [],
                                               cutoff=stamp, observed=stamp))
        req = self.requirements({self.mac: 2, self.nas: 1})
        agents = ledger.ledger_snapshot(self.db, source_requirements=req)['agents']['codex']
        self.assertEqual(agents['execution_status'], 'partial')
        self.assertEqual(agents['count'], 1)
        self.assertEqual(agents['observed_at'], '2026-10-24T12:00:00Z')

    def test_existing_ledger_has_no_implicit_source_or_receipt(self):
        run = self.run_for(self.mac, [event()])
        ledger.ingest_runs(self.db, [run])
        req = self.requirements({self.mac: 1})
        self.assertFalse(admission(self.db, **req)['eligible'])
        original = ledger.ledger_snapshot(self.db)
        with self.assertRaisesRegex(ValueError, 'admission'):
            ledger.ledger_snapshot(self.db, source_requirements=req)
        ledger.ingest_runs(self.db, [run], source_checkpoints=self.bind(self.mac, 1, run))
        self.assertTrue(admission(self.db, **req)['eligible'])
        with self.assertRaisesRegex(ValueError, 'mandatory'):
            ledger.ledger_snapshot(self.db)
        self.assertEqual(ledger.ledger_snapshot(self.db, source_requirements=req)['summary'], original['summary'])
        with self.assertRaisesRegex(ValueError, 'checkpoints required'):
            ledger.ingest_runs(self.db, [run])

    def test_same_root_on_two_hosts_consumes_only_one_global_identity(self):
        self.ingest(self.mac, 1, [event(), event('laptop-only')])
        later = CUTOFF + timedelta(hours=1)
        self.ingest(self.nas, 1, [event(), event('storage-only')], cutoff=later)
        requirements = self.requirements({self.nas: 1, self.mac: 1}, later)
        result = admission(self.db, **requirements)
        self.assertFalse(result['eligible'])
        self.assertIn('stale online source', result['gaps'])
        requirements['offline_hosts'] = ('laptop',)
        result = admission(self.db, **requirements)
        self.assertTrue(result['eligible'])
        self.assertEqual(result['rows'][1]['status'], 'offline')
        self.assertTrue(result['rows'][1]['received_at'])
        report = ledger.ledger_snapshot(self.db, source_requirements=requirements)
        self.assertEqual(report['quality']['trusted_events'], 3)
        self.assertEqual(report['providers']['codex']['last_successful_cutoff'], '2026-10-24T12:00:00Z')
        self.assertEqual(report['history_audit']['codex']['retained_events_not_in_latest'], 0)
        self.assertNotIn('laptop', json.dumps(report))
        self.assertNotIn(self.mac.source, json.dumps(report))
        self.assertIn('omitted registered source', admission(self.db, **self.requirements({self.nas: 1}))['gaps'])

    def test_unknown_range_and_partial_same_host_cannot_hide_behind_offline(self):
        self.ingest(self.mac, 1, [event()])
        self.ingest(self.other, 1, [event('second')])
        req = self.requirements({self.mac: 2, self.other: 1}, offline=('laptop',))
        before = admission(self.db, **req)
        self.assertIn('unknown required range', before['gaps'])
        self.ingest(self.mac, 2, [event()], errors={'codex': 1})
        result = admission(self.db, **req)
        self.assertFalse(result['eligible'])
        self.assertEqual(result['rows'][0]['status'], 'partial')
        self.assertEqual(result['rows'][0]['last_complete_sequence'], 1)
        self.assertEqual(result['rows'][1]['status'], 'offline')
        self.ingest(self.mac, 3, [event()], cutoff=CUTOFF+timedelta(days=1))
        req['required'][self.mac] = 3
        self.assertTrue(admission(self.db, **req)['eligible'])

    def test_exact_replay_is_idempotent_and_nonidentical_sequence_rolls_back(self):
        run = self.ingest(self.mac, 1, [event()])
        bound = self.bind(self.mac, 1, run)
        replay = ledger.ingest_runs(self.db, [run], source_checkpoints=bound)
        self.assertEqual(replay['new_event_versions'], 0)
        self.assertEqual(replay['new_run_event_links'], 0)
        bad = self.run_for(self.mac, [event('later')])
        for receipt in [self.bind(self.mac, 1, bad), self.bind(self.mac, 3, bad),
                        self.bind(self.other, 2, bad), self.bind(self.mac, True, bad),
                        self.bind(self.mac, 2, bad, '2000-01-01T00:00:00Z')]:
            with self.assertRaises(ValueError):
                ledger.ingest_runs(self.db, [bad], source_checkpoints=receipt)
        with closing(sqlite3.connect(self.db)) as db:
            for table in ('event_versions', 'capture_runs', 'source_checkpoints'):
                self.assertEqual(db.execute('SELECT COUNT(*) FROM '+table).fetchone()[0], 1)

    def test_divergent_versions_stay_auditable_but_cannot_be_promoted(self):
        self.ingest(self.mac, 1, [event()])
        self.ingest(self.nas, 1, [event(fresh_input=11)])
        req = self.requirements({self.mac: 1, self.nas: 1})
        self.assertIn('conflicting evidence', admission(self.db, **req)['gaps'])
        with self.assertRaisesRegex(ValueError, 'conflicting evidence'):
            ledger.ledger_snapshot(self.db, source_requirements=req)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM event_versions').fetchone()[0], 2)

    def test_new_provider_key_for_existing_observation_blocks_instead_of_adding(self):
        old = antigravity_event('old', ['2026-10-20T15:00:00Z'])
        legacy = self.run_for(self.ag, [old])
        ledger.ingest_runs(self.db, [legacy])
        new = replace(old, key='antigravity:'+digest('stronger'))
        self.ingest(self.ag, 1, [new])
        req = self.requirements({self.ag: 1})
        self.assertIn('ambiguous cross-version identity', admission(self.db, **req)['gaps'])
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            ledger.ledger_snapshot(self.db, source_requirements=req)

    def test_row_number_is_not_a_global_identity(self):
        old = antigravity_event('old', ['2026-10-20T15:00:00Z'])
        other = antigravity_event('other', ['2026-10-20T15:00:00Z'])
        self.ingest(self.ag, 1, [old])
        self.ingest(self.ag, 2, [old, other])
        req = self.requirements({self.ag: 2})
        self.assertTrue(admission(self.db, **req)['eligible'])
        self.assertEqual(ledger.ledger_snapshot(self.db, source_requirements=req)['quality']['trusted_events'], 2)

    def test_missing_checkpoint_table_and_future_receipt_fail_closed(self):
        run = self.run_for(self.mac, [event()])
        future = '2026-11-03T00:00:00Z'
        ledger.ingest_runs(self.db, [run], source_checkpoints=self.bind(self.mac, 1, run, future))
        self.assertIn('future receipt', admission(self.db, **self.requirements({self.mac: 1}))['gaps'])
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("DROP TABLE source_checkpoints")
        with self.assertRaises(ledger.LedgerIntegrityError):
            ledger.ledger_snapshot(self.db)

    def test_receipt_replay_cannot_refresh_an_older_source(self):
        run = self.ingest(self.mac, 1, [event()])
        req = self.requirements({self.mac: 1})
        expected = admission(self.db, **req)
        later = self.bind(self.mac, 1, run, self.as_of)
        ledger.ingest_runs(self.db, [run], source_checkpoints=later)
        self.assertEqual(admission(self.db, **req), expected)
        with self.assertRaisesRegex(ValueError, 'rebound'):
            ledger.ingest_runs(self.db, [run], source_checkpoints=self.bind(self.nas, 1, run))

    def test_disappearance_after_offline_cutoff_remains_visible(self):
        self.ingest(self.mac, 1, [event()])
        later = CUTOFF + timedelta(hours=1)
        lost = event('later', timestamp='2026-10-24T12:05:00Z')
        self.ingest(self.nas, 1, [lost], cutoff=later)
        self.ingest(self.nas, 2, [], cutoff=later+timedelta(hours=1))
        req = self.requirements({self.mac: 1, self.nas: 2}, later, offline=('laptop',))
        snapshot = ledger.ledger_snapshot(self.db, source_requirements=req)
        self.assertEqual(snapshot['history_audit']['codex']['retained_events_not_in_latest'], 1)
        self.assertEqual(snapshot['providers']['codex']['coverage_status'], 'partial')
        self.assertEqual(snapshot['quality']['trusted_events'], 2)

    def test_multiple_roots_bind_atomically_and_cannot_partially_replace_a_group(self):
        from tokenometer.capture import persist_run
        from tokenometer.models import CollectionResult
        run = persist_run(self.root / 'runs', [event()], {'codex': CollectionResult(stats={'errors': 0, **self.inventory('codex', 2)})},
                          CUTOFF, None, 'UTC', '2026-10-22T12:00:00Z',
                          {'codex': [Path('/example/a'), Path('/example/b')]}, {})
        first = self.bind(self.mac, 1, run)
        with self.assertRaisesRegex(ValueError, 'inventory'):
            ledger.ingest_runs(self.db, [run], source_checkpoints=first)
        run_id = next(iter(first))
        first[run_id].extend(self.bind(self.other, 1, run)[run_id])
        ledger.ingest_runs(self.db, [run], source_checkpoints=first)
        req = self.requirements({self.mac: 1, self.other: 1})
        self.assertTrue(admission(self.db, **req)['eligible'])
        self.ingest(self.other, 2, [event('different')])
        req['required'][self.other] = 2
        self.assertIn('split source inventory', admission(self.db, **req)['gaps'])

    def test_changed_slot_with_same_owner_time_and_counters_is_not_assumed_disjoint(self):
        old = antigravity_event('older', ['2026-10-20T15:00:00Z'])
        ref = dict(old.counter_receipt['source_refs'][0], index=42, source=digest('other-store'))
        updated = replace(old, key='antigravity:'+digest('changed'),
                          counter_receipt=dict(old.counter_receipt, source_refs=[ref]))
        self.ingest(self.ag, 1, [old])
        self.ingest(self.ag, 2, [updated])
        self.assertIn('ambiguous cross-version identity',
                      admission(self.db, **self.requirements({self.ag: 2}))['gaps'])

    def test_new_binding_cannot_hide_omitted_legacy_root(self):
        old = self.run_for(self.other, [event()])
        ledger.ingest_runs(self.db, [old])
        self.ingest(self.mac, 1, [event('new')])
        req = self.requirements({self.mac: 1})
        self.assertIn('omitted retained source', admission(self.db, **req)['gaps'])
        with self.assertRaisesRegex(ValueError, 'omitted retained source'):
            ledger.ledger_snapshot(self.db, source_requirements=req)
        ledger.ingest_runs(self.db, [old], source_checkpoints=self.bind(self.other, 1, old))
        req['required'][self.other] = 1
        self.assertTrue(admission(self.db, **req)['eligible'])

    def test_returning_host_resumes_only_through_contiguous_complete_receipts(self):
        later = CUTOFF + timedelta(hours=2)
        self.ingest(self.mac, 1, [event()])
        self.ingest(self.nas, 1, [event(), event('other')], cutoff=later)
        req = self.requirements({self.mac: 1, self.nas: 1}, later, offline=('laptop',))
        self.assertTrue(admission(self.db, **req)['eligible'])
        req['offline_hosts'] = ()
        req['required'][self.mac] = 3
        catchup = self.run_for(self.mac, [event(), event('resumed')], cutoff=later)
        final = self.bind(self.mac, 3, catchup)
        with self.assertRaisesRegex(ValueError, 'sequence gap'):
            ledger.ingest_runs(self.db, [catchup], source_checkpoints=final)
        self.assertFalse(admission(self.db, **req)['eligible'])
        missing = self.run_for(self.mac, [event()], cutoff=later-timedelta(hours=1))
        checkpoints = dict(final)
        checkpoints.update(self.bind(self.mac, 2, missing))
        ledger.ingest_runs(self.db, [catchup, missing], source_checkpoints=checkpoints)
        before = ledger.ledger_snapshot(self.db, source_requirements=req)
        self.assertEqual(before['quality']['trusted_events'], 3)
        self.assertEqual(before['providers']['codex']['latest_cutoff'], '2026-10-24T14:00:00Z')
        ledger.ingest_runs(self.db, [missing, catchup], source_checkpoints=checkpoints)
        after = ledger.ledger_snapshot(self.db, source_requirements=req)
        self.assertEqual(after['summary'], before['summary'])
        self.assertEqual(admission(self.db, **req)['rows'][0]['last_complete_sequence'], 3)

    def test_cutoff_cannot_regress_or_advance_via_unknown_offline_host(self):
        self.ingest(self.mac, 1, [event()])
        with self.assertRaisesRegex(ValueError, 'regressed'):
            self.ingest(self.mac, 2, [event()], cutoff=CUTOFF-timedelta(hours=1))
        with self.assertRaisesRegex(ValueError, 'Unrecognized'):
            admission(self.db, **self.requirements({self.mac: 1}, offline=('unknown',)))
        with self.assertRaisesRegex(ValueError, 'timezone'):
            admission(self.db, required={self.mac: 1}, as_of=self.as_of, through='2026-10-20')
