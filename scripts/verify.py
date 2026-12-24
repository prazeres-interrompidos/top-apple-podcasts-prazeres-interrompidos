"""One deep Apple verification, requested by Marta; publish only real improvements."""
import concurrent.futures
import datetime as dt
import json
import os
from pathlib import Path
import uuid

import collect as c

HOURS = (1, 3, 6, 13, 15, 16, 20, 23)
LIMIT = 250


def request_slot(root, now):
    """Use the explicit, fresh Lisbon slot; never infer or replay an old request."""
    payload = json.loads((root / 'verification-request.json').read_text())
    if (payload.get('schema_version') != 1
            or payload.get('requested_by') != 'chatgpt_schedule'
            or payload.get('mode') != 'verify_improvements'):
        raise ValueError('Pedido de verificação inválido.')
    slot = dt.datetime.fromisoformat(payload['scheduled_for_lisbon'])
    requested = dt.datetime.fromisoformat(payload['requested_at_utc'].replace('Z', '+00:00'))
    if slot.tzinfo is None or requested.tzinfo is None:
        raise ValueError('Hora sem fuso.')
    local = slot.astimezone(c.LISBON)
    if (local.hour not in HOURS or local.minute or local.second or local.microsecond
            or local.date() != now.astimezone(c.LISBON).date()
            or slot.utcoffset() != local.utcoffset()
            or not slot <= requested <= now
            or not dt.timedelta(0) <= now - slot <= dt.timedelta(minutes=45)):
        raise ValueError('Pedido fora da sua ronda ou desatualizado.')
    return local


def verification_path(root, slot):
    return root / 'archive/verifications' / str(slot.year) / (slot.strftime('%Y-%m-%dT%H%M') + '.json')


def read_archive(root):
    """Compare against both old automatic runs and retained daily positions."""
    rows = []
    for path in sorted((root / 'archive/daily').glob('*/*.json')):
        rows.extend(json.loads(path.read_text())['observations'])
    for path in sorted((root / 'archive/runs').glob('*/*.json')):
        run = json.loads(path.read_text())
        if run.get('scope') != 'diagnostic':
            rows.extend(run.get('observations', []))
    return rows


def trusted(row):
    return (row.get('apple_id') == c.APPLE_ID and row.get('status') == 'ranked'
            and row.get('quality') == 'comprovado_na_lista'
            and row.get('divergent') is False
            and row.get('source') in {'apple_ids', 'apple_rss'}
            and type(row.get('rank')) is int
            and 1 <= row['rank'] <= (250 if row['source'] == 'apple_ids' else 200)
            and row.get('chart_type') == 'shows'
            and row.get('url') == c.source_url(row['country'], row['category'], row['source']))


def key(row):
    return row['date'], row['country'], row['category']


def best_map(rows):
    return {key(r): r for r in c.daily_best(rows)}


def strict_improvements(observed, baseline):
    existing = best_map(baseline)
    return [r for r in c.daily_best([r for r in observed if trusted(r)])
            if key(r) not in existing or r['rank'] < existing[key(r)]['rank']]


def horizon_metrics(pairs, observed, baseline, date, dispensed, baseline_known):
    """Deduplicate primary/fallback; report depth as measured, not requested."""
    old = best_map(baseline)
    samples = {}
    for r in observed:
        samples.setdefault((r['country'], r['category']), []).append(r)
    counts = dict(expected=len(pairs), attempted=0, accessible=0,
                  unavailable=0, unattempted=0, dispensed=0,
                  sufficient=0, insufficient=0, unknown=0)
    histogram = {str(n): 0 for n in range(1, LIMIT + 1)}
    details = {}
    for country, category in pairs:
        pair = (country, category)
        previous = old.get((date, country, category))
        target = previous['rank'] - 1 if previous else LIMIT
        detail = details.setdefault(country, {})
        if pair in dispensed:
            counts['dispensed'] += 1
            detail[category] = [None, 0, 'dispensed']
            continue
        group = samples.get(pair, [])
        if not group:
            counts['unattempted'] += 1
            detail[category] = [None, target, 'unattempted']
            continue
        counts['attempted'] += 1
        depths = [r['count'] for r in group
                  if r.get('status') in {'ranked', 'not_found'}
                  and r.get('divergent') is not True
                  and type(r.get('count')) is int and 0 < r['count'] <= LIMIT]
        if not depths:
            counts['unavailable'] += 1
            detail[category] = [None, target, 'unavailable']
            continue
        depth = max(depths)
        counts['accessible'] += 1
        histogram[str(depth)] += 1
        if not baseline_known:
            counts['unknown'] += 1
            detail[category] = [depth, None, 'unknown']
            continue
        if depth >= target:
            counts['sufficient'] += 1
            detail[category] = [depth, target, 'sufficient']
        else:
            counts['insufficient'] += 1
            detail[category] = [depth, target, 'insufficient']
    counts['depth_by_pair'] = details
    counts['depth_fields'] = ['actual_depth', 'required_horizon', 'status']
    counts['actual_depth_histogram'] = {k: v for k, v in histogram.items() if v}
    return counts


def observe(pairs, countries, run_id):
    """Use exactly the existing collector's source, throttle, validation and fallback."""
    rows = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(c.fetch_observation, cc, g, 'apple_ids', run_id, countries)
                   for cc, g in pairs]
        for future in concurrent.futures.as_completed(futures):
            rows.append(future.result())
            if len(rows) % 30 == 0:
                print(f'Listas primárias: {len(rows)}/{len(pairs)}', flush=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(c.fetch_observation, cc, g, 'apple_rss', run_id, countries)
                   for cc, g in c.fallback_jobs(rows)]
        for future in concurrent.futures.as_completed(futures):
            row = future.result()
            row['fallback'] = True
            rows.append(row)
    c.mark_divergences(rows)
    return sorted(rows, key=lambda x: (x['country'], x['category'], x['source']))


def execute(root, slot, now=None):
    """No updates to ranking outputs for an unchanged or unprovable result."""
    path = verification_path(root, slot)
    if path.exists():
        print('Ronda já verificada; não repetir consultas.', flush=True)
        return None
    date = slot.date().isoformat()
    config = json.loads((root / 'config.json').read_text())
    countries = {row['code']: row['name'] for row in config['countries']}
    pairs = [(cc, g) for cc in sorted(countries, key=lambda x: (x != 'pt', x)) for g in c.CATEGORIES]
    archive = read_archive(root)
    manual_before = c.read_manual_records()
    before = archive + (manual_before or [])
    existing = best_map(before)
    # First place cannot improve. Keep full validated source for all other pairs.
    dispensed = {pair for pair in pairs if existing.get((date, *pair), {}).get('rank') == 1}
    started = now.isoformat() if now else c.utcnow()
    run_id = started[:19].replace(':', '').replace('-', '') + '-' + uuid.uuid4().hex[:6]
    observed = observe([pair for pair in pairs if pair not in dispensed], countries, run_id)
    # Re-read manual export after Apple observations: a concurrent manual check
    # must not turn a tie or worsening into an apparent improvement.
    manual_after = c.read_manual_records()
    baseline_known = manual_after is not None
    baseline = archive + (manual_before or []) + (manual_after or [])
    # Never silently attribute observations across local midnight to this slot.
    same_day = [r for r in observed if r.get('date') == date]
    metrics = horizon_metrics(pairs, observed, baseline, date, dispensed, baseline_known)
    improvements = strict_improvements(same_day, baseline)
    candidates = len(improvements)
    decision = ('baseline_unavailable' if not baseline_known else
                'date_changed' if len(same_day) != len(observed) else
                'improved' if improvements else 'no_confirmed_improvement')
    finish = c.utcnow()
    run = {'id': run_id, 'started_at_utc': started, 'finished_at_utc': finish,
           'trigger': 'push', 'scheduled_for_lisbon': slot.isoformat(),
           'workflow_url': os.environ.get('MONITOR_RUN_URL'),
           'coverage_expected': len(pairs), 'coverage_market_count': len(countries),
           'status': 'partial' if (any(r['status'] in {'error','empty'} for r in observed)
                                    or metrics['insufficient'] or metrics['unknown']
                                    or metrics['unattempted'] or metrics['unavailable']) else 'completed',
           'scope': 'global', 'retention_policy': 'daily_best_positions_v1',
           'errors': sum(r['status'] == 'error' for r in observed),
           'empty_lists': sum(r['status'] == 'empty' for r in observed),
           'ranked_observations': sum(r['status'] == 'ranked' for r in observed),
           'observations': observed}
    summary = {'schema_version': 1, 'scheduled_for_lisbon': slot.isoformat(),
               'started_at_utc': started, 'finished_at_utc': finish,
               'workflow_url': run['workflow_url'], 'run_id': run_id,
               'decision': decision, 'manual_baseline_complete': baseline_known,
               'coverage': metrics, 'collection_summary': c.compact_run(run)['collection_summary'],
               'improvements': candidates if decision == 'improved' else 0,
               'potential_improvements': candidates if decision in {'baseline_unavailable','date_changed'} else 0}
    if decision == 'improved':
        # Only the strict improvement rows enter the ranking archive. Merge
        # validated manual records (already published there) simultaneously.
        # Avoid tie substitutions or unrelated historical rewrites.
        manual_new = strict_improvements(manual_after + (manual_before or []), archive)
        c.update_daily_archive(root, manual_new + improvements)
        compact = c.compact_run(run)
        compact['observations'] = []
        c.dump(root / 'archive/runs' / started[:4] / (run_id + '.json'), compact)
        c.build_public(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.json.tmp')
    temporary.write_text(json.dumps(summary, ensure_ascii=False, separators=(',', ':')) + '\n')
    temporary.replace(path)
    print(json.dumps({**summary, 'coverage': {k: v for k, v in metrics.items()
                     if k != 'depth_by_pair'}}, ensure_ascii=False), flush=True)
    return summary


def main():
    root = c.ROOT
    now = dt.datetime.now(dt.timezone.utc)
    slot = request_slot(root, now)
    execute(root, slot)


if __name__ == '__main__':
    main()
