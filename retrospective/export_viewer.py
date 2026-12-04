"""Export the replay for the offline replay viewer (presentation demo). Read-only on the replay database.

    python -m retrospective.export_viewer          # VM; writes data/retro/out/viewer.json

Per snapshot (market x cutoff): question, race, cutoff, market price, every system's probability, the frozen Term 1
combiner (retrospective/frozen_combiner.json; fitted on these same 24 h replay snapshots, so IN-SAMPLE here), the
outcome, and the multi_verified answer (rationale, flags, cited and offered documents with their times). The forecasts
are the ones scored by score_replay (status 'ok', written before the R8 hard stop). Scores are copied from
data/retro/out/scores.json and combiner_report.json when present (the numbers in the report), never recomputed here.
No model calls. The output contains news headlines and model text: it stays in data/ (git-ignored; the repo is public).
"""
import argparse
import csv
import json
import pathlib
import sqlite3
import sys

import numpy as np

from retrospective import score_replay as sr

ROOT = pathlib.Path(__file__).resolve().parents[1]
OUT = ROOT / 'data' / 'retro' / 'out'
FROZEN = ROOT / 'retrospective' / 'frozen_combiner.json'
SYSTEMS = ['llm_no_retrieval', 'base_rate_agent', 'news_agent', 'single_agent_rag', 'single_agent_kx',
           'multi_unverified', 'multi_verified']           # multi_no_social omitted, as in the report (Ch 6)
DETAIL = ['multi_verified', 'news_agent', 'base_rate_agent', 'llm_no_retrieval']


def lg(p):
    p = np.clip(float(p), 0.01, 0.99)
    return float(np.log(p / (1 - p)))


def apply_frozen(params, row):
    """p = sigmoid(intercept + sum(coef_i * logit(clip(input_i)))), exactly as frozen_combiner.json states."""
    vals = [row.get(c) for c in params['inputs']]
    if any(v is None for v in vals):
        return None
    z = params['intercept'] + sum(b * lg(v) for b, v in zip(params['coef'], vals))
    return float(1 / (1 + np.exp(-z)))


def num(v):
    return None if v is None or (isinstance(v, float) and np.isnan(v)) else float(v)


def details(con):
    """Earliest scored answer per (snapshot, system) for the systems whose reasoning is shown."""
    out = {}
    q = f'''SELECT snapshot_id, system, probability, result_json, evidence_json FROM forecasts
            WHERE status='ok' AND generated_at <= ? AND system IN ({",".join("?" * len(DETAIL))})
            ORDER BY generated_at, rowid'''
    for sid, system, p, res, ev in con.execute(q, (sr.HARD_STOP, *DETAIL)):
        if (sid, system) in out:
            continue
        r = json.loads(res)
        out[(sid, system)] = dict(probability=p, rationale=r.get('rationale', ''), flags=r.get('flags', []),
                                  cited=r.get('evidence_ids', []), offered=json.loads(ev))
    return out


def export(db=sr.DB, selection=sr.SELECTION, frozen_path=FROZEN, out_dir=OUT):
    frame = sr.load(db, selection)
    frozen = json.loads(pathlib.Path(frozen_path).read_text(encoding='utf-8'))
    con = sqlite3.connect(pathlib.Path(db).resolve().as_uri() + '?mode=ro', uri=True)
    try:
        meta = {sid: dict(cutoff=c, question=q, scheduled_end=e) for sid, c, q, e in con.execute(
            '''SELECT s.snapshot_id, s.cutoff, v.question, v.scheduled_end
               FROM snapshots s JOIN market_versions v ON v.version_id = s.version_id''')}
        det = details(con)
        doc_ids = {d for v in det.values() for d in v['offered'] + v['cited']}
        docs = {}
        for i in range(0, len(doc_ids), 500):
            chunk = list(doc_ids)[i:i + 500]
            for did, title, src, url, pub, avail in con.execute(
                    f'''SELECT document_id, title, source, url, published_at, available_at FROM documents
                        WHERE document_id IN ({",".join("?" * len(chunk))})''', chunk):
                docs[did] = dict(title=title, source=src, url=url, published_at=pub, available_at=avail)
        run = con.execute('SELECT run_id, model, provider FROM forecast_runs ORDER BY created_at').fetchall()
    finally:
        con.close()
    with open(selection, encoding='utf-8') as f:
        race = {r['market_id']: r['event_title'] for r in csv.DictReader(f)}

    snaps, leaks = [], 0
    for r in frame.sort_values(['event_group', 'market_id', 'horizon']).to_dict('records'):
        sid, m = r['snapshot_id'], meta[r['snapshot_id']]
        probs = {s: num(r.get(s)) for s in SYSTEMS}
        row = dict(market=num(r['market']), **probs)
        combined = {}
        if r['horizon'] == frozen['horizon_hours']:          # frozen at 24 h only (R7, R14)
            for name, params in frozen['models'].items():
                combined[name] = apply_frozen(params, row)
        answers = {}
        for s in DETAIL:
            d = det.get((sid, s))
            if not d:
                continue
            offered = [dict(id=x, **docs[x]) for x in d['offered'] if x in docs]
            leaks += sum(o['available_at'] > m['cutoff'] for o in offered)
            answers[s] = dict(rationale=d['rationale'], flags=d['flags'], cited=d['cited'],
                              offered=sorted(offered, key=lambda o: -o['available_at']))
        snaps.append(dict(snapshot_id=sid, market_id=str(r['market_id']), race=race.get(str(r['market_id']), ''),
                          event_group=str(r['event_group']), question=m['question'], cutoff=m['cutoff'],
                          scheduled_end=m['scheduled_end'], horizon=int(r['horizon']), outcome=int(r['outcome']),
                          market=num(r['market']), systems=probs, combined=combined, answers=answers))
    if leaks:
        raise SystemExit(f'{leaks} offered document(s) have available_at after the cutoff: check before any demo')

    def optional(name):
        p = pathlib.Path(out_dir) / name
        return json.loads(p.read_text(encoding='utf-8')) if p.exists() else None

    data = dict(
        note='Replay of the 3 Nov 2026 US midterm markets. EXPLORATORY: the model training data may include these '
             'elections. Combined systems are fitted on these same 24 h snapshots (in-sample).',
        runs=[dict(run_id=a, model=b, provider=c) for a, b, c in run],
        frozen=dict(frozen_at=frozen['frozen_at'], primary=frozen['primary'], comparator=frozen['comparator'],
                    models=frozen['models'], horizon_hours=frozen['horizon_hours'], training=frozen['training']),
        scores=optional('scores.json'), combiner_report=optional('combiner_report.json'),
        snapshots=snaps)
    pathlib.Path(out_dir).mkdir(parents=True, exist_ok=True)
    path = pathlib.Path(out_dir) / 'viewer.json'
    path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    return path, data


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--db', default=str(sr.DB))
    args = ap.parse_args()
    path, data = export(db=args.db)
    s = data['snapshots']
    for h in (24, 168):
        hs = [x for x in s if x['horizon'] == h]
        print(f'{h} h: {len(hs)} snapshots, {len({x["event_group"] for x in hs})} race clusters, '
              f'{sum(1 for x in hs if "multi_verified" in x["answers"])} with a multi_verified answer')
    print('documents shown:', len({o['id'] for x in s for a in x['answers'].values() for o in a['offered']}))
    print('scores.json included:', data['scores'] is not None, '| combiner_report.json included:',
          data['combiner_report'] is not None)
    print(f'wrote {path} ({path.stat().st_size / 1e6:.1f} MB); no offered document is later than its cutoff')
    return 0


if __name__ == '__main__':
    sys.exit(main())
