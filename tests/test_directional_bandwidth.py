"""Directional bandwidth regression tests; no network access required."""
import os, sys, tempfile, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_tmp = tempfile.TemporaryDirectory(prefix='linkpilot-directional-bw-')
os.environ['DATA_DIR'] = _tmp.name
from app import db, quality


class DirectionalBandwidthTest(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        conn = getattr(db._local, 'conn', None)
        if conn is not None:
            conn.close()
            db._local.conn = None

    def metrics(self, up=49, down=295):
        return {'up_mbits': up, 'down_mbits': down, 'loss_pct': 0,
                'rtt_avg': 20, 'mdev_ms': 1, 'retr_total': 0}

    def test_asymmetric_backend_uses_directional_baselines(self):
        result = quality.evaluate(
            self.metrics(),
            {'machine_bandwidth': '300M', 'machine_bandwidth_up': '50M',
             'machine_bandwidth_down': '300M'},
            {'target_bandwidth': '300M', 'target_bandwidth_up': '300M',
             'target_bandwidth_down': '300M'},
        )
        self.assertEqual(result['throughput_baseline_up_mbps'], 50)
        self.assertEqual(result['throughput_baseline_down_mbps'], 300)
        self.assertNotIn('上行吞吐偏低', result['rating_tags'])
        self.assertNotIn('下行吞吐偏低', result['rating_tags'])

    def test_only_low_uplink_is_reported(self):
        result = quality.evaluate(
            self.metrics(up=20),
            {'bandwidth_up': '50M', 'bandwidth_down': '300M'},
            {'target_bandwidth_up': '300M', 'target_bandwidth_down': '300M'},
        )
        self.assertIn('上行吞吐偏低', result['rating_tags'])
        self.assertNotIn('下行吞吐偏低', result['rating_tags'])

    def test_machine_and_run_snapshots_keep_directional_values(self):
        db.init_db()
        target = db.create_machine({'name': 'target', 'role': 'target', 'region': '',
                                    'bandwidth': '300M', 'bandwidth_up': '300M',
                                    'bandwidth_down': '300M'})
        backend = db.create_machine({'name': 'backend', 'role': 'backend', 'region': '',
                                     'bandwidth': '300M', 'bandwidth_up': '50M',
                                     'bandwidth_down': '300M'})
        self.assertEqual(backend['bandwidth_up'], '50M')
        self.assertEqual(backend['bandwidth_down'], '300M')
        rid = db.create_run(target, [backend['id']], 4, target_host='192.0.2.1')
        run = db.get_run(rid)
        item = db.get_run_items(rid)[0]
        self.assertEqual(run['target_bandwidth_up'], '300M')
        self.assertEqual(run['target_bandwidth_down'], '300M')
        self.assertEqual(item['machine_bandwidth_up'], '50M')
        self.assertEqual(item['machine_bandwidth_down'], '300M')


if __name__ == '__main__':
    unittest.main()
