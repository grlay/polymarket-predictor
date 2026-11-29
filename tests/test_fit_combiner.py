"""R7 combiner fit, leave-one-race-out and freeze file, on synthetic data."""
import unittest

import numpy as np

from retrospective import fit_combiner as fc
from tests.test_score_replay import frame


class CombinerTests(unittest.TestCase):
    def test_weights_give_each_cluster_total_one(self):
        f = frame(n_clusters=5)
        w = f.assign(w=fc.weights(f)).groupby('event_group').w.sum()
        self.assertTrue(np.allclose(w, 1.0))

    def test_informative_agent_gets_positive_weight_and_frozen_file_is_complete(self):
        f = frame(n_clusters=30, better='multi_verified')
        report, frozen = fc.run(f)
        self.assertGreater(report['c']['estimate'], 0)
        self.assertEqual(len(report['c']['ci95']), 2)
        self.assertEqual(frozen['models']['hybrid_verified']['inputs'], ['market', 'multi_verified'])
        self.assertEqual(frozen['models']['market_calibrated']['inputs'], ['market'])
        self.assertEqual(frozen['training']['snapshots'], 60)
        self.assertEqual(frozen['clip'], [0.01, 0.99])
        self.assertIn('bayes_logistic_correction', frozen['sensitivity'])
        for k in ('market', 'fixed_50_50', 'market_calibrated_loo', 'hybrid_verified_loo', 'bayes_correction_loo'):
            self.assertIn(k, report['loo_brier'])
        self.assertLess(report['loo_brier']['hybrid_verified_loo'], report['loo_brier']['market'])

    def test_prediction_matches_the_formula(self):
        f = frame(n_clusters=10)
        params = dict(inputs=['market', 'multi_verified'], intercept=0.2, coef=[1.0, 0.5])
        expected = 1 / (1 + np.exp(-(0.2 + fc.lg(f.market) + 0.5 * fc.lg(f.multi_verified))))
        self.assertTrue(np.allclose(fc.predict(params, f), expected))

    def test_data_hash_is_stable_and_sensitive(self):
        f = frame(n_clusters=6)
        self.assertEqual(fc.data_hash(f), fc.data_hash(f.sample(frac=1, random_state=3)))
        g = f.copy(); g.loc[0, 'outcome'] = 1 - g.loc[0, 'outcome']
        self.assertNotEqual(fc.data_hash(f), fc.data_hash(g))


if __name__ == '__main__':
    unittest.main()
