"""Replay viewer export and page build on a small synthetic replay database (real schema)."""
import csv
import json
import pathlib
import sqlite3
import tempfile
import unittest

import numpy as np

from retrospective import export_viewer as ev
from retrospective import score_replay as sr
from src.dashboard import build_viewer

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEADLINE = 1793768340                      # 2026-11-04T04:59:00Z
SYSTEMS = sr.AGENTS + sr.COMPONENTS


def make_db(path, late_doc=False):
    con = sqlite3.connect(path)
    con.executescript((ROOT / 'src' / 'db' / 'schema.sql').read_text(encoding='utf-8'))
    con.execute("INSERT INTO forecast_runs VALUES ('run1', 0, '{}', 'h', 'gemini-test', 'google', 'p', 'real')")
    sel = []
    for g in range(3):
        for m in range(2):
            mid = f'{g}{m}'
            con.execute("INSERT INTO markets VALUES (?,?,?,?,?,0,'real')", (mid, mid, f'ev{g}', mid + 'y', mid + 'n'))
            con.execute("INSERT INTO market_versions VALUES (?,?,0,0,?,'r',?,'c',1,1,1,'p','x')",
                        ('v' + mid, mid, f'Will candidate {m} win race {g}?', DEADLINE))
            y = int(m == 0)
            con.execute("INSERT INTO resolutions VALUES (?,?,?,?,?,'t','final','x')", (mid, y, DEADLINE, DEADLINE, DEADLINE))
            sel.append(dict(market_id=mid, event_id=f'ev{g}', event_title=f'Race {g}', eligible_24h='yes', eligible_168h='yes'))
            for h in (24, 168):
                sid, cut = f'{mid}-{h}', DEADLINE - h * 3600
                con.execute("INSERT INTO prices VALUES (?,?,?,?,?,?,'mid',0,NULL,NULL,'p','x')",
                            ('p' + sid, mid, cut, cut, cut, .6 if y else .4))
                con.execute("INSERT INTO snapshots VALUES (?,?,?,?,?,?,?,'{}','retro','real','c')",
                            (sid, mid, 'v' + mid, cut, h, .6 if y else .4, 'p' + sid))
                doc = f'd{sid}'
                avail = cut + (60 if late_doc else -7200)
                con.execute("INSERT INTO documents VALUES (?,?,?,'body','AP','news',?,?,?,'h','p','x','real','headline')",
                            (doc, 'https://x/' + doc, f'Headline for {sid}', avail, avail, avail))
                for s in SYSTEMS:
                    p = .7 if y else .3
                    res = dict(probability=p, evidence_ids=[doc], rationale=f'{s} reasoning', flags=[])
                    con.execute("INSERT INTO forecasts VALUES (?,?,?,?,?,'ok',?,?,?)",
                                (f'f{sid}{s}', 'run1', sid, s, p, json.dumps(res), json.dumps([doc]), cut + 10))
    con.commit()
    con.close()
    return sel


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def run_export(self, late_doc=False):
        db = self.dir / 'retro.sqlite'
        sel = make_db(db, late_doc)
        with open(self.dir / 'selection.csv', 'w', newline='', encoding='utf-8') as f:
            w = csv.DictWriter(f, fieldnames=list(sel[0]))
            w.writeheader()
            w.writerows(sel)
        return ev.export(db=db, selection=self.dir / 'selection.csv', out_dir=self.dir / 'out')

    def test_export_contents(self):
        path, data = self.run_export()
        self.assertTrue(path.exists())
        s = data['snapshots']
        self.assertEqual(len(s), 12)
        a = next(x for x in s if x['snapshot_id'] == '00-24')
        self.assertEqual((a['race'], a['outcome'], a['market']), ('Race 0', 1, .6))
        self.assertEqual(set(a['systems']), set(ev.SYSTEMS))
        self.assertEqual(a['answers']['multi_verified']['offered'][0]['title'], 'Headline for 00-24')
        self.assertIsNone(data['scores'])
        # frozen combiner applied at 24 h only, with the formula in the frozen file
        frozen = json.loads(ev.FROZEN.read_text(encoding='utf-8'))['models']['hybrid_verified']
        z = frozen['intercept'] + frozen['coef'][0] * np.log(.6 / .4) + frozen['coef'][1] * np.log(.7 / .3)
        self.assertAlmostEqual(a['combined']['hybrid_verified'], 1 / (1 + np.exp(-z)))
        b = next(x for x in s if x['snapshot_id'] == '00-168')
        self.assertEqual(b['combined'], {})

    def test_document_after_cutoff_stops_export(self):
        with self.assertRaises(SystemExit):
            self.run_export(late_doc=True)

    def test_page_embeds_data_and_escapes_script_end(self):
        path, data = self.run_export()
        data['snapshots'][0]['question'] = 'Evil </script><script>alert(1)</script>?'
        path.write_text(json.dumps(data), encoding='utf-8')
        out = build_viewer.build(path, self.dir / 'viewer.html')
        page = out.read_text(encoding='utf-8')
        self.assertNotIn('/*__DATA__*/null', page)
        self.assertEqual(page.count('</script>'), 1)
        self.assertIn('Race 0', page)


if __name__ == '__main__':
    unittest.main()
