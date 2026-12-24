"""TCP 重传是低权重辅助指标，历史、文本和 JSON 的评分口径应一致。"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import quality  # noqa: E402


class RetransmissionRatingTest(unittest.TestCase):
    def rate(self, **values):
        metrics = dict(up_mbits=49, down_mbits=295, loss_pct=0,
                       retr_total=500, transfer_total_mb=1024)
        metrics.update(values)
        return quality.evaluate(metrics, {'bandwidth': '300M', 'bandwidth_up': '50M'})

    def test_full_speed_penalty_capped_even_for_extreme_retransmissions(self):
        for count in (500, 50000, 5000000):
            with self.subTest(count=count):
                mt = self.rate(retr_total=count)
                self.assertEqual(mt['rating_code'], 'A')
                self.assertEqual(mt['rating_penalty'], 1)
                self.assertEqual(mt['rating_summary'], '吞吐达标，重传偏高')
                self.assertEqual(mt['rating_tags'], ['重传偏高'])
                self.assertIn('重传', mt['rating_advice'])
                self.assertIn('本次扣 1 分', mt['rating_detail'])
                self.assertTrue(mt['needs_attention'])

    def test_density_and_small_sample_guard(self):
        for count, mib in [(0, 1024), (499, 1024), (500, 2048), (9, 1)]:
            with self.subTest(count=count, mib=mib):
                mt = self.rate(retr_total=count, transfer_total_mb=mib)
                self.assertEqual(mt['rating_code'], 'S')
                self.assertFalse(mt['needs_attention'])
                self.assertIn('重传', mt['rating_summary'])
        self.assertEqual(self.rate(retr_total=10, transfer_total_mb=20)['rating_penalty'], 1)

    def test_primary_issues_still_come_first(self):
        for changes, reason in [({'up_mbits': 25}, '上行吞吐偏低'),
                                ({'down_mbits': 105}, '下行吞吐偏低'),
                                ({'loss_pct': 0.4}, '存在丢包'),
                                ({'loss_pct': 1, 'up_mbits': 10}, '丢包且上行吞吐偏低')]:
            with self.subTest(reason=reason):
                base = self.rate(retr_total=0, **changes)
                mt = self.rate(**changes)
                self.assertEqual(mt['rating_penalty'], base['rating_penalty'] + 1)
                self.assertEqual(mt['rating_summary'], reason + '，重传偏高')
                self.assertEqual(mt['rating_advice'], base['rating_advice'])
        self.assertEqual(self.rate(down_mbits=None)['rating_code'], '?')

    def test_udp_skips_tcp_even_when_only_the_run_marks_udp(self):
        for udp in (True, False):
            mt = self.rate(udp=udp)
            quality.evaluate(mt, {'bandwidth': '300M', 'bandwidth_up': '50M'}, {'udp': not udp})
            self.assertEqual(mt['rating_code'], 'S')
            self.assertNotIn('重传', mt['rating_summary'] + mt['rating_detail'])
            self.assertNotIn('重传偏高', mt['rating_tags'])

    def test_missing_or_invalid_values_do_not_downgrade(self):
        for key in ('retr_total', 'transfer_total_mb'):
            for value in (None, -1, 'unknown', float('inf'), float('nan'), 0):
                with self.subTest(key=key, value=value):
                    self.assertEqual(self.rate(**{key: value})['rating_code'], 'S')
        self.assertIn('重传未计分', self.rate(transfer_total_mb=None)['rating_summary'])

    def test_directions_without_counters_do_not_dilute_density(self):
        up = '[  5] 0.00-10.00 sec 16777216 Bytes 13.4 Mbits/sec 10 sender'
        down = '[  5] 0.00-10.00 sec 1 GBytes 859 Mbits/sec sender\n' \
               '[  5] 0.00-10.00 sec 1 GBytes 859 Mbits/sec receiver'
        mt = quality.parse_metrics('', up, down)
        self.assertEqual(mt['retr_transfer_mb'], 16)
        self.assertEqual(mt['transfer_total_mb'], 1040)
        mt['loss_pct'] = 0
        quality.evaluate(mt, {'bandwidth': '10M'})
        self.assertIn('640 次/GiB', mt['rating_detail'])
        self.assertEqual(mt['rating_penalty'], 1)

    def test_partial_json_bytes_do_not_inflate_density(self):
        sent = {'bits_per_second': 500e6, 'retransmits': 300}
        def raw(sender):
            return json.dumps({'end': {'sum_sent': sender, 'sum_received': {'bits_per_second': 500e6}}})
        mt = quality.parse_metrics('', raw(sent), raw(dict(sent, bytes=1024**3)))
        self.assertEqual(mt['retr_total'], 600)
        self.assertIsNone(mt['retr_transfer_mb'])
        mt['loss_pct'] = 0
        quality.evaluate(mt, {'bandwidth': '500M'})
        self.assertEqual(mt['rating_code'], 'S')
        self.assertIn('重传未计分', mt['rating_summary'])

    def test_history_and_markdown_regrade_without_mutating_stored_metrics(self):
        raw = json.dumps(dict(up_mbits=490, down_mbits=495, loss_pct=0, retr_total=800,
                              transfer_total_mb=1024, rating_code='S', rating_summary='表现正常'))
        item = dict(status='done', machine_name='test', machine_region='', machine_bandwidth='500M',
                    metrics=raw)
        report = quality.build_report({}, {}, [item])
        self.assertIn('**A 良好** | 吞吐达标，重传偏高', report)
        self.assertEqual(item['metrics'], raw)
        quality.refresh_item_rating(item, {})
        quality.refresh_item_rating(item, {})
        self.assertEqual(item['metrics_obj']['rating_penalty'], 1)
        self.assertEqual(quality.run_summary({}, [item])['attention_count'], 1)


if __name__ == '__main__':
    unittest.main()
