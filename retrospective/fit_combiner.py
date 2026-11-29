"""R7 combiner: fit on the replay (validation set), leave-one-race-out, bootstrap CI on c, then FREEZE.

    python -m retrospective.fit_combiner      # VM, read-only on the replay DB; writes
                                              #   data/retro/out/combiner_report.json (all numbers)
                                              #   data/retro/out/frozen_combiner.json (the frozen models: download, commit)

Models (decisions log R7; R11 decision GO -> the hybrid is fitted):
  * hybrid_verified:   p = sigma(a + b*logit(market) + c*logit(multi_verified))
  * market_calibrated: p = sigma(a + b*logit(market))                      (RQ1 comparator)
  * sensitivity, frozen as declared (never primary): fixed 50/50 log-odds average of market and multi_verified, and the
    existing BayesianLogisticCorrection (src/models/calibrator.py, prior_sd 1.0).
Data: 24 h snapshots where every agent system has a forecast (cohort A, R5), labels from the replay DB. Inputs clipped to
[0.01, 0.99] before the logit. L2 logistic regression, C = 1.0 fixed (no tuning), event-balanced weights (each race
cluster weighs 1 in total, split equally over its markets). Out-of-sample quality: leave one race cluster out. c: race-
cluster percentile bootstrap, 2000 draws, seed 2605. The frozen file is committed before any live test outcome is joined
to live forecasts (R7). 168 h models are not fitted: the 168 h replay is partial (R7, R14).
"""
import hashlib
import json
import pathlib
import sys
from datetime import datetime, timezone

import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression

from retrospective import score_replay as sr
from src.evaluation.stats_tests import paired_cluster_bootstrap
from src.models.calibrator import BayesianLogisticCorrection

ROOT = pathlib.Path(__file__).resolve().parents[1]
OUT = ROOT / 'data' / 'retro' / 'out'
CLIP, C, SEED, DRAWS = (0.01, 0.99), 1.0, 2605, 2000
INPUTS = {'market_calibrated': ['market'], 'hybrid_verified': ['market', 'multi_verified']}


def lg(p):
    p = np.clip(np.asarray(p, dtype=float), *CLIP)
    return np.log(p / (1 - p))


def weights(frame):
    markets_per_cluster = frame.groupby('event_group').market_id.transform('nunique')
    rows_per_market = frame.groupby('market_id').market_id.transform('size')
    return (1.0 / (markets_per_cluster * rows_per_market)).to_numpy(float)


def fit(frame, inputs):
    if frame.outcome.nunique() < 2:
        raise ValueError('Need both outcomes to fit')
    x = np.column_stack([lg(frame[c]) for c in inputs])
    model = LogisticRegression(C=C, max_iter=5000)
    model.fit(x, frame.outcome.astype(int), sample_weight=weights(frame))
    return dict(inputs=inputs, intercept=float(model.intercept_[0]), coef=[float(v) for v in model.coef_[0]])


def predict(params, frame):
    z = params['intercept'] + sum(b * lg(frame[c]) for b, c in zip(params['coef'], params['inputs']))
    return 1 / (1 + np.exp(-z))


def bayes_frame(frame):
    f = frame.copy()
    f['market_price'] = np.clip(f.market, *CLIP)
    f['multi_verified'] = np.clip(f.multi_verified, *CLIP)
    return f


def leave_one_race_out(frame):
    out = frame.copy()
    for name in ('loo_market_calibrated', 'loo_hybrid_verified', 'loo_bayes'):
        out[name] = np.nan
    for cluster in frame.event_group.unique():
        train, test = frame[frame.event_group != cluster], frame.event_group == cluster
        for model, inputs in INPUTS.items():
            out.loc[test, f'loo_{model}'] = predict(fit(train, inputs), frame[test])
        b = BayesianLogisticCorrection(1.0).fit(bayes_frame(train), weights(train))
        out.loc[test, 'loo_bayes'] = b.predict(bayes_frame(frame[test]))
    return out


def bootstrap_c(frame):
    rng = np.random.default_rng(SEED)
    clusters = frame.event_group.unique()
    groups = {c: frame[frame.event_group == c] for c in clusters}
    draws = []
    for _ in range(DRAWS):
        pick = rng.choice(clusters, len(clusters), replace=True)
        sample = pd.concat([groups[c].assign(event_group=f'{c}#{i}') for i, c in enumerate(pick)])
        if sample.outcome.nunique() < 2:
            continue
        draws.append(fit(sample, INPUTS['hybrid_verified'])['coef'][1])
    return dict(draws=len(draws), ci95=np.quantile(draws, [.025, .975]).tolist())


def data_hash(frame):
    cols = ['snapshot_id', 'market_id', 'event_group', 'outcome', 'market', 'multi_verified']
    text = frame[cols].sort_values('snapshot_id').to_csv(index=False, float_format='%.10g')
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def run(frame):
    a = frame[frame.horizon == 24].dropna(subset=sr.AGENTS).reset_index(drop=True)
    loo = leave_one_race_out(a)
    scores = {name: sr.weighted(loo, col, sr.brier_rows) for name, col in
              (('market', 'market'), ('fixed_50_50', 'fixed_50_50'), ('market_calibrated_loo', 'loo_market_calibrated'),
               ('hybrid_verified_loo', 'loo_hybrid_verified'), ('bayes_correction_loo', 'loo_bayes'))}
    paired = {'hybrid_vs_market_calibrated': paired_cluster_bootstrap(loo, 'loo_hybrid_verified', 'loo_market_calibrated'),
              'hybrid_vs_market': paired_cluster_bootstrap(loo, 'loo_hybrid_verified', 'market'),
              'market_calibrated_vs_market': paired_cluster_bootstrap(loo, 'loo_market_calibrated', 'market')}
    final = {m: fit(a, i) for m, i in INPUTS.items()}
    bayes = BayesianLogisticCorrection(1.0).fit(bayes_frame(a), weights(a))
    frozen = dict(
        frozen_at=datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'), decision_rows=['R7', 'R11', 'R14', 'R16'],
        primary='hybrid_verified', comparator='market_calibrated',
        formula='p = sigmoid(intercept + sum(coef_i * logit(clip(input_i, 0.01, 0.99))))',
        clip=list(CLIP), C=C, weights='event-balanced: each race cluster sums to 1', horizon_hours=24,
        training=dict(snapshots=int(len(a)), clusters=int(a.event_group.nunique()), yes=int(a.outcome.sum()),
                      data_sha256=data_hash(a)),
        models=final,
        sensitivity=dict(fixed_50_50='p = sigmoid(0.5*logit(market) + 0.5*logit(multi_verified)), inputs clipped',
                         bayes_logistic_correction=dict(beta=bayes.beta.tolist(), prior_sd=1.0)))
    report = dict(loo_brier=scores, paired=paired, c=dict(estimate=final['hybrid_verified']['coef'][1], **bootstrap_c(a)),
                  frozen=frozen)
    return report, frozen


def main():
    report, frozen = run(sr.load())
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / 'combiner_report.json').write_text(json.dumps(report, indent=1), encoding='utf-8')
    (OUT / 'frozen_combiner.json').write_text(json.dumps(frozen, indent=1), encoding='utf-8')
    t = frozen['training']
    print(f"training: {t['snapshots']} snapshots, {t['clusters']} clusters, {t['yes']} YES; data sha256 {t['data_sha256'][:12]}")
    for m, p in frozen['models'].items():
        print(f"  {m:<18} intercept {p['intercept']:+.3f}  coef {[round(v, 3) for v in p['coef']]}  inputs {p['inputs']}")
    c = report['c']
    print(f"c (weight on logit(multi_verified)): {c['estimate']:+.3f}  95% CI [{c['ci95'][0]:+.3f}, {c['ci95'][1]:+.3f}] ({c['draws']} draws)")
    print('leave-one-race-out Brier:', {k: round(v, 4) for k, v in report['loo_brier'].items()})
    for k, v in report['paired'].items():
        ci = v['ci95']
        print(f"  {k:<30} diff {v['mean_brier_difference']:+.4f}  CI [{ci[0]:+.4f}, {ci[1]:+.4f}]")
    print('Frozen models written to data/retro/out/frozen_combiner.json: download it and commit it as the freeze.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
