"""Private full-capture admission. Never publish host names or source aliases.

A trusted receiver supplies the host binding, contiguous sequence and durable
receipt time. An independent inventory supplies the expected final sequence and
minimum online cutoff. Neither is inferred from successfully imported rows.
Existing captures retain their identities. Registration adds lineage only.
"""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
import re

from . import ledger
from .models import digest, utc_timestamp


@dataclass(frozen=True, order=True)
class Source:
    host: str
    provider: str
    source: str  # digest(str(root)) from the verified private inventory

    def __post_init__(self):
        if (not isinstance(self.host, str) or not re.fullmatch(r'[A-Za-z0-9._-]{1,128}', self.host)
                or self.provider not in ledger.PROVIDERS
                or not isinstance(self.source, str) or not re.fullmatch(r'[a-f0-9]{64}', self.source)):
            raise ValueError('Invalid private source identity')


@dataclass(frozen=True)
class Checkpoint:
    source: Source
    sequence: int
    received_at: str


def _instant(value):
    canonical = utc_timestamp(value)
    if canonical is None:
        raise ValueError('Expected a timestamp with timezone')
    return datetime.fromisoformat(canonical.replace('Z', '+00:00'))


def registered(db):
    version = db.execute("SELECT value FROM ledger_meta WHERE key='source_coverage'").fetchone()
    table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_checkpoints'").fetchone()
    if not table and not version:
        return False
    if not table or version != ('1',):
        raise ledger.LedgerIntegrityError('Incomplete private coverage extension')
    return True


def _codex_transport(stats, warnings, collection):
    """Only trusted, manifest-verified collectors can attest to physical order."""
    if warnings == []:
        return (not stats.get('legacy_events_suppressed_modern_overlap')
                and ledger._provider_coverage_status(stats, []) == 'qualified')
    if (warnings != ['codex_legacy_modern_overlap'] or stats.get('warnings') != warnings
            or stats.get('status') != 'partial' or stats.get('incomplete') is not True):
        return False
    pairs = ledger._safe_count(stats.get('ordered_response_snapshot_pairs'))
    if not pairs:
        return False
    platform = collection.get('summary', {}).get('platforms', {}).get('codex', {})
    params = collection.get('parameters', {})
    reconciliation = collection.get('reconciliation', {})
    if (ledger._safe_count(platform.get('events')) != pairs
            or ledger._safe_count(platform.get('total')) != ledger._safe_count(stats.get('legacy_suppressed_token_upper_bound'))
            or ledger._safe_count(platform.get('total')) is None
            or collection.get('since') is not None or collection.get('project_filter') is not None
            or params.get('snapshot_mode') != 'full' or params.get('exclude_session_hashes') != []
            or set(reconciliation) != {'duplicates_removed', 'conflicting_keys', 'receipt_conflicts',
                                       'future_excluded', 'before_since_excluded', 'sessions_excluded'}
            or any(ledger._safe_count(v) != 0 for v in reconciliation.values())):
        return False
    if any(ledger._safe_count(stats.get(key)) != pairs for key in (
            'events', 'modern_records_seen', 'modern_events', 'legacy_snapshots_seen',
            'legacy_events', 'legacy_events_suppressed_modern_overlap')):
        return False
    return (ledger._provider_coverage_status({**stats, 'incomplete': False}, []) == 'qualified'
            and not stats.get('modern_missing_fields')
            and all(ledger._safe_count(stats.get(key)) == 0 for key in (
                'legacy_events_emitted', 'legacy_resets', 'legacy_mismatches',
                'legacy_baseline_exclusions', 'legacy_missing_counter_snapshots',
                'modern_records_missing_response_id', 'files_missing_session_metadata',
                'future_records', 'legacy_future_snapshots', 'undated_records', 'duplicates')))


def _complete(collection, provider, roots):
    """Transport completeness is separate from historical metadata quality."""
    data = collection['providers'][provider]
    stats = data['stats']
    inv = stats.get('source_inventory')
    if not isinstance(inv, dict) or not isinstance(roots, list) or not roots:
        return False
    read, found = ledger._provider_file_counts(provider, stats)
    if (collection.get('execution_status') != 'complete'
            or collection['reconciliation'].get('conflicting_keys', 0)
            or ledger._safe_count(stats.get('errors')) != 0
            or read is None or read != found or not found
            or ledger._safe_count(inv.get('roots_supplied')) != len(roots)
            or len(set(roots)) != len(roots)
            or any(stats.get(k) for k in ('read_errors', 'schema_errors', 'discovery_errors',
                 'malformed_records', 'conflicting_events_excluded', 'conflicts', 'resets'))):
        return False
    if provider == 'codex':
        return (_codex_transport(stats, data.get('warnings'), collection)
                and ledger._safe_count(stats.get('roots_supplied')) == len(roots)
                and ledger._safe_count(stats.get('missing_sources')) == 0
                and ledger._safe_count(inv.get('missing_sources')) == 0
                and ledger._safe_count(inv.get('jsonl_files_read')) == read
                and ledger._safe_count(inv.get('jsonl_files_discovered')) == found)
    # Antigravity always declares metadata_incomplete. Counters may have
    # unknown optional fields or dates even after a complete database read.
    # Keep those flags on the snapshot and never infer historical completeness.
    return (data.get('warnings') == [] and stats.get('missing_sources') == []
            and ledger._safe_count(inv.get('roots_present')) == len(roots)
            and ledger._safe_count(inv.get('roots_missing')) == 0
            and ledger._safe_count(inv.get('roots_with_candidates')) == len(roots)
            and not stats.get('failure_diagnostics') and not stats.get('conflicting_identity_groups')
            and not stats.get('timestamp_conflict_events') and not stats.get('incomplete'))


def agent_freshness(db, rows, summary):
    """Keep global deduplicated counts. Report the oldest usable source read."""
    for provider, result in summary.items():
        required = [row for row in rows if row['source'].provider == provider]
        if not required or result['count'] is None:
            continue
        good = []
        for row in required:
            source = row['source']
            latest = db.execute("""
                SELECT c.run_id, a.observed_at_utc, a.cutoff_utc
                  FROM source_checkpoints c JOIN agent_runs a USING(run_id,provider)
                 WHERE c.host=? AND c.provider=? AND c.source=? AND a.execution_status='complete'
                 ORDER BY c.seq DESC LIMIT 1""", (source.host, provider, source.source)).fetchone()
            if not latest or latest[0] != row['run_id'] or row['status'] != 'complete':
                result['execution_status'] = 'partial'
            if latest:
                good.append(latest)
        if good:
            result['observed_at'] = min((v[1] for v in good), key=_instant)
            if provider == 'codex':
                result['cutoff'] = min((v[2] for v in good), key=_instant)


def register(db, runs, checkpoints):
    """Called under the ingestion transaction, after receipt validation."""
    active = registered(db)
    if checkpoints is None:
        if active and runs:
            raise ValueError('Source checkpoints required for this ledger')
        return
    if not runs or not isinstance(checkpoints, Mapping) or set(checkpoints) != set(runs):
        raise ValueError('Checkpoint set must match the verified captures')
    if not active:
        db.execute("""CREATE TABLE source_checkpoints (
            host TEXT NOT NULL, provider TEXT NOT NULL, source TEXT NOT NULL,
            seq INTEGER NOT NULL CHECK(seq>0), received TEXT NOT NULL,
            run_id TEXT NOT NULL REFERENCES capture_runs(run_id),
            PRIMARY KEY(host,provider,source,seq), UNIQUE(run_id,provider,source))""")
        db.execute("INSERT INTO ledger_meta VALUES('source_coverage','1')")

    entries = []
    for run_id, run in runs.items():
        rows = list(checkpoints[run_id])
        inventory = json.loads(run['source_inventory_json'])
        providers = run['collection']['providers']
        if not rows or any(not isinstance(r, Checkpoint) or not isinstance(r.source, Source) for r in rows):
            raise ValueError('Invalid source checkpoints')
        if len({r.source.host for r in rows}) != 1:
            raise ValueError('One capture must bind to one host')
        expected = set()
        for provider in providers:
            roots = inventory.get(provider)
            if not isinstance(roots, list) or not roots or not all(isinstance(s, str) and s for s in roots):
                raise ValueError('Unknown source inventory')
            expected.update((provider, digest(root)) for root in roots)
        if len(rows) != len(expected) or {(r.source.provider, r.source.source) for r in rows} != expected:
            raise ValueError('Checkpoint inventory mismatch')
        for r in rows:
            if type(r.sequence) is not int or r.sequence < 1:
                raise ValueError('Invalid source sequence')
            if not _instant(run['cutoff']) <= _instant(run['completed_at']) <= _instant(r.received_at):
                raise ValueError('Invalid capture or receipt order')
            entries.append((r.source, r.sequence, run_id, utc_timestamp(r.received_at), run['cutoff']))

    for source, seq, run_id, received, cutoff in sorted(entries):
        key = (source.host, source.provider, source.source)
        prev = db.execute("""SELECT seq, received, collection_json FROM source_checkpoints
            JOIN capture_runs USING(run_id) WHERE host=? AND provider=? AND source=?
            ORDER BY seq DESC LIMIT 1""", key).fetchone()
        if prev and seq <= prev[0]:
            old = db.execute("""SELECT run_id FROM source_checkpoints
                WHERE host=? AND provider=? AND source=? AND seq=?""", (*key, seq)).fetchone()
            if old != (run_id,):
                raise ValueError('Source sequence already committed with different evidence')
            # A retransmission may arrive later. Preserve the first durable
            # receipt, including its original freshness and cutoff.
            continue
        if db.execute("""SELECT 1 FROM source_checkpoints
                         WHERE run_id=? AND provider=? AND source=?""",
                      (run_id, source.provider, source.source)).fetchone():
            raise ValueError('Capture checkpoint cannot be rebound')
        if seq != (prev[0]+1 if prev else 1):
            raise ValueError('Source sequence gap')
        if prev and (_instant(received) < _instant(prev[1])
                     or _instant(cutoff) < _instant(json.loads(prev[2])['cutoff'])):
            raise ValueError('Source checkpoint regressed')
        db.execute("INSERT INTO source_checkpoints VALUES(?,?,?,?,?,?)", (*key, seq, received, run_id))


def _ambiguous_identity(db):
    """A stronger key can hide an older key under a different digest.

    Old receipts don't retain all provider aliases. A collision in a session
    and slot is a reason to stop, never authorization to merge two events.
    Multiple distinct records can occupy one row. Allow a group observed
    together, but hold a change in membership between captures at that slot.
    """
    slots = {}
    collisions = {}

    def observe(signature, key):
        first = slots.setdefault(signature, key)
        if key != first:
            collisions.setdefault(signature, {first}).add(key)

    for key, payload in db.execute("""SELECT event_key,payload_json FROM event_versions
                                     WHERE platform='antigravity'"""):
        event = json.loads(payload)
        for owner in event['session_aliases']:
            # A copied store can renumber rows. A dated, matching vector in
            # the same conversation is another potential join, never an ID.
            if event['timestamp'] is not None:
                dated = (owner, _instant(event['timestamp']), event['fresh_input'],
                         event['cache_read'], event['cache_write'], event['output'])
                observe(dated, key)
            for ref in event['counter_receipt']['source_refs']:
                slot = (owner, ref['kind'], ref['index'], ref['retry'])
                observe(slot, key)
    if not collisions:
        return False
    # Leave only contested signatures in memory during the lineage scan.
    slots.clear()
    suspicious = {frozenset(keys) for keys in collisions.values()}
    # The run_events PK is ordered by run. Scan once instead of looking up
    # every possible collision in every historical snapshot.
    groups = {}
    for group in suspicious:
        for key in group:
            groups.setdefault(key, []).append(group)
    present = {}
    previous = None
    for run_id, key in db.execute("""
            SELECT DISTINCT run_id,event_key FROM run_events
            WHERE event_key GLOB 'antigravity:*' ORDER BY run_id"""):
        if run_id != previous:
            if any(len(group) != n for group, n in present.items()):
                return True
            present.clear()
            previous = run_id
        for group in groups.get(key, ()):
            present[group] = present.get(group, 0) + 1
    return any(len(group) != n for group, n in present.items())


def inspect(db, *, required, as_of, through, offline_hosts=()):
    """Return private evidence for one read transaction. No authorization effect."""
    now, minimum = _instant(as_of), _instant(through)
    if (minimum > now or not isinstance(required, Mapping) or not required or
            not all(isinstance(s, Source) and type(n) is int and n > 0 for s, n in required.items())):
        raise ValueError('Invalid required sources or observation window')
    if isinstance(offline_hosts, str):
        raise ValueError('Expected a collection of explicitly offline hosts')
    offline = set(offline_hosts)
    if not offline <= {s.host for s in required}:
        raise ValueError('Unrecognized offline host')
    rows = {s: {'source': s, 'sequence': None, 'last_complete_sequence': None, 'cutoff': None,
                'received_at': None, 'run_id': None, 'status': 'unknown'} for s in required}
    gaps = set()
    if registered(db):
        for host, provider, root, seq, received, run_id, metadata, inventory in db.execute("""
            SELECT host,provider,source,seq,received,run_id,collection_json,source_inventory_json
              FROM source_checkpoints LEFT JOIN capture_runs USING(run_id)
             ORDER BY host,provider,source,seq"""):
            source = Source(host, provider, root)
            if source not in rows:
                gaps.add('omitted registered source')
                continue
            row = rows[source]
            if seq != (row['sequence'] or 0)+1 or metadata is None:
                raise ledger.LedgerIntegrityError('Missing source lineage')
            row['sequence'] = seq
            collection = json.loads(metadata)
            cutoff = utc_timestamp(collection['cutoff'])
            if not _instant(cutoff) <= _instant(collection['completed_at']) <= _instant(received):
                raise ledger.LedgerIntegrityError('Inconsistent source timing')
            if _instant(received) > now:
                gaps.add('future receipt')
            if _complete(collection, provider, json.loads(inventory).get(provider)):
                row.update(last_complete_sequence=seq, cutoff=cutoff, received_at=received, run_id=run_id)
        # Earlier ledgers lack host bindings. A root retained from those
        # captures still needs explicit inventory coverage. Matching its
        # path never assigns the legacy events to a particular host.
        seen = {(s.provider, s.source) for s in rows}
        for raw, inventory in db.execute('SELECT collection_json,source_inventory_json FROM capture_runs'):
            roots = json.loads(inventory)
            for provider in json.loads(raw)['providers']:
                paths = roots.get(provider)
                if (not isinstance(paths, list) or not paths
                        or not all(isinstance(p, str) and p and (provider, digest(p)) in seen for p in paths)):
                    gaps.add('omitted retained source')
        if _ambiguous_identity(db):
            gaps.add('ambiguous cross-version identity')
    if db.execute('SELECT 1 FROM event_state WHERE conflicted=1 LIMIT 1').fetchone():
        gaps.add('conflicting evidence')
    for source, row in rows.items():
        if row['sequence'] != required[source]:
            gaps.add('unknown required range')
        elif row['last_complete_sequence'] != row['sequence']:
            row['status'] = 'partial'
            gaps.add('incomplete source')
        elif source.host in offline:
            row['status'] = 'offline'
        elif _instant(row['cutoff']) < minimum:
            row['status'] = 'stale'
            gaps.add('stale online source')
        else:
            row['status'] = 'complete'
    # The capture format attributes events to a run, not to an arbitrary
    # subset of its roots. A split group would retain stale visibility for
    # the replaced roots. Require a coherent inventory per active run.
    active = {}
    for source, row in rows.items():
        if row['run_id']:
            active.setdefault((row['run_id'], source.provider), set()).add(source.source)
    for (run_id, provider), roots in active.items():
        raw, = db.execute("SELECT source_inventory_json FROM capture_runs WHERE run_id=?", (run_id,)).fetchone()
        if roots != {digest(root) for root in json.loads(raw)[provider]}:
            gaps.add('split source inventory')
    return {'eligible': not gaps, 'gaps': sorted(gaps), 'rows': list(rows.values())}


def admission(path, **requirements):
    """Inspect an existing private ledger, without creating any host claims.

    Supply required={Source: final_sequence}, as_of (observation time),
    through (minimum online cutoff) and optional offline_hosts. Use aware
    ISO timestamps and independently verified, one-based sequence numbers.
    Offline status only waives the cutoff minimum for a dated complete
    checkpoint. An eligible source set still needs all other release gates.
    Pass the same requirements to ledger_snapshot for transactional recheck.
    """
    with closing(ledger._connect(Path(path), create=False)) as db:
        db.execute('BEGIN')
        ledger._assert_projection_coverage(db)
        return inspect(db, **requirements)
