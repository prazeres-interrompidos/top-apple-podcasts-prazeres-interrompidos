import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import verify as v
import collect as c

DATE = '2026-12-24'
SLOT = dt.datetime.fromisoformat(DATE + 'T15:00:00+00:00')


def row(country='pt', category='1482', rank=3, count=250, source='apple_ids', date=DATE, status=None):
    return {'id': f'fixture:{country}:{category}:{source}:{rank}', 'run_id': 'fixture',
            'apple_id': c.APPLE_ID, 'country': country, 'category': category,
            'source': source, 'chart_type': 'shows', 'date': date,
            'rank':rank,'count':count,'url': c.source_url(country, category, source),
            'status':status or ('ranked' if rank else 'not_found'),
            'quality':'comprovado_na_lista' if rank else 'ausente_na_lista',
            'divergent':False,'observed_at_utc':date+'T14:00:00+00:00'}


def setup(root):
    c.dump(root / 'config.json', {'countries': [{'code':'pt','name':'Portugal'},{'code':'br','name':'Brazil'}],
                                 'schedule':{'times':['15:00']}})
    c.dump(root / 'archive/historical/history.json', [])
    c.dump(root / 'archive/historical/consultations.json', [])
    c.dump(root / 'archive/historical/peaks.json', [])
    c.update_daily_archive(root, [row(rank=3),row(category='1301',rank=1),row(date='2026-12-23',country='br',rank=1)])
    c.dump(root/'archive/runs/2026/earlier.json',{'id':'prior','started_at_utc':DATE+'T06:00:00+00:00',
          'scope':'global','status':'completed','observations':[]})
    c.build_public(root)


class VerifyTests(unittest.TestCase):
    def test_strict_improvement_and_new_day(self):
        old = [row(rank=3),row(country='br',rank=1,date='2026-12-23')]
        new = [row(rank=3),row(rank=5),row(country='br',rank=169)]
        self.assertEqual([(r['country'],r['rank']) for r in v.strict_improvements(new, old)], [('br',169)])
        self.assertEqual(v.strict_improvements([row(rank=2)],old)[0]['rank'],2)
        bad = row(rank=1)
        bad['divergent']=True
        self.assertEqual(v.strict_improvements([bad],old),[])

    def test_depths_deduplicate_fallback_and_waive_top_one(self):
        pairs = [('pt','1482'),('pt','1301'),('br','1482'),('br','1301'),('br','26'),('pt','26')]
        old = [row(rank=3),row(category='1301',rank=1)]
        rows = [row(rank=None,count=2),row('br',rank=None,count=12),
                row('br','1301',rank=None,count=0,status='empty'),
                row('br','1301',rank=None,count=200,source='apple_rss'),
                row('br','26',rank=None,count=0,status='error')]
        m = v.horizon_metrics(pairs,rows,old,DATE,{('pt','1301')},True)
        self.assertEqual((m['attempted'],m['accessible'],m['sufficient'],m['insufficient'],
                          m['unavailable'],m['unattempted'],m['dispensed']), (4,3,1,2,1,1,1))
        self.assertEqual(m['actual_depth_histogram'],{'2':1,'12':1,'200':1})
        self.assertEqual(m['depth_by_pair']['br']['1301'],[200,250,'insufficient'])

    def test_unchanged_round_preserves_every_ranking_file(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); setup(root)
            before={p.relative_to(root):p.read_bytes() for p in root.rglob('*.json')}
            observed=[row(rank=4),row('br',rank=None,count=250)]
            with patch.object(c,'read_manual_records',return_value=[]), patch.object(v,'observe',return_value=observed) as mock:
                result=v.execute(root,SLOT,now=SLOT)
                self.assertEqual(result['decision'],'no_confirmed_improvement')
                self.assertNotIn(('pt','1301'),mock.call_args.args[0])
                self.assertIsNone(v.execute(root,SLOT,now=SLOT))
                self.assertEqual(mock.call_count,1)
            for path, data in before.items(): self.assertEqual((root/path).read_bytes(),data)
            saved=json.loads(v.verification_path(root,SLOT).read_text())
            self.assertEqual(saved['coverage']['dispensed'],1)
            self.assertNotIn('observations',saved)

    def test_new_and_better_publish_same_observations_only(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); setup(root)
            old=(root/'archive/daily/2026/2026-12-23.json').read_bytes()
            # Manual record discovered between before/after; a tied Apple rank must not publish as improvement.
            manual=row(category='26',rank=150); manual['id']='manual'
            observed=[row(rank=2),row('br',rank=173),row(category='26',rank=150)]
            with patch.object(c,'read_manual_records',side_effect=[[],[manual]]), patch.object(v,'observe',return_value=observed) as mock:
                result=v.execute(root,SLOT,now=SLOT)
                self.assertEqual(mock.call_count,1)
            self.assertEqual(result['decision'],'improved')
            self.assertEqual(result['improvements'],2)
            result=json.loads((root/'public/latest.json').read_text())['run']['observations']
            self.assertEqual({(r['country'],r['category']):r['rank'] for r in result},
                             {('pt','1482'):2,('pt','1301'):1,('pt','26'):150,('br','1482'):173})
            self.assertEqual((root/'archive/daily/2026/2026-12-23.json').read_bytes(),old)
            self.assertEqual(next(r for r in result if r['category']=='26')['selected_observation_id'],'manual')

    def test_manual_baseline_failure_and_cross_midnight_do_not_write_results(self):
        for manual_after, observed, expected in [(None,[row(rank=2)],'baseline_unavailable'),
                ([],[row(rank=2,date='2026-12-25')],'date_changed')]:
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as d:
                root=Path(d); setup(root); before=(root/'public/latest.json').read_bytes()
                with patch.object(c,'read_manual_records',side_effect=[[],manual_after]), patch.object(v,'observe',return_value=observed):
                    result=v.execute(root,SLOT,now=SLOT)
                self.assertEqual(result['decision'],expected)
                self.assertEqual(result['improvements'],0)
                self.assertEqual((root/'public/latest.json').read_bytes(),before)

    def test_guard_all_eight_lisbon_slots_dst_and_no_stale_or_future(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            for date, offset in [('2026-12-24','+00:00'),('2027-07-01','+01:00')]:
                for hour in v.HOURS:
                    slot=dt.datetime.fromisoformat(f'{date}T{hour:02d}:00:00{offset}')
                    c.dump(root/'verification-request.json', {'schema_version':1,'requested_by':'chatgpt_schedule',
                        'mode':'verify_improvements','scheduled_for_lisbon':slot.isoformat(),
                        'requested_at_utc':(slot+dt.timedelta(minutes=1)).astimezone(dt.timezone.utc).isoformat()})
                    self.assertEqual(v.request_slot(root,slot+dt.timedelta(minutes=2)),slot)
                    with self.assertRaises(ValueError): v.request_slot(root,slot-dt.timedelta(seconds=1))
                    with self.assertRaises(ValueError): v.request_slot(root,slot+dt.timedelta(minutes=46))
