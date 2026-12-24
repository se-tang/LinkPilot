"""Run the actual detail renderer's Ping helper with representative polling snapshots."""
import json
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which('node'), 'Node.js is required to execute the UI renderer')
class PingProgressUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        js = (Path(__file__).resolve().parents[1] / 'app/static/app.js').read_text(encoding='utf-8')
        cls.helper = js[js.index('function pingProgressHtml('):js.index('function renderRunDetail(')]

    def render(self, snapshots, total=20):
        script = self.helper + f'console.log(JSON.stringify({json.dumps(snapshots)}.map(n => pingProgressHtml(n, {total}))));'
        result = subprocess.run(['node', '-'], input=script, capture_output=True,
                                encoding='utf-8', check=True)
        return json.loads(result.stdout)

    def test_live_sequence_is_not_a_confirmed_count(self):
        rows = self.render([dict(stage='post', sent=0, size=20, observed=i) for i in [1, 10, 20]])
        for html, current in zip(rows, [1, 10, 20]):
            self.assertIn(f'width:{5 * current}%', html)
            self.assertIn(f'<strong>{current}/20</strong>', html)
            self.assertIn('已确认 0/20', html)
            self.assertIn(f'aria-valuenow="{current}"', html)
            self.assertIn('role="progressbar"', html)

    def test_split_handoff_does_not_jump_or_double_count(self):
        rows = self.render([
            dict(stage='pre', sent=0, size=8, observed=8),
            dict(stage='ready', sent=8, size=8, observed=8),
            dict(stage='post', sent=8, size=12, observed=0),
            dict(stage='post', sent=8, size=12, observed=5),
            dict(stage='post', sent=8, size=12, observed=99),
            dict(stage='tail', sent=20, size=12, observed=0),
        ])
        for html, pct in zip(rows, [40, 40, 40, 65, 100, 100]):
            self.assertIn(f'width:{pct}%', html)
        self.assertIn('本段 5/12', rows[3])
        self.assertIn('已确认 8/20', rows[3])

    def test_small_steps_are_not_rounded_to_zero(self):
        html, = self.render([dict(stage='post', size=2000, observed=1)], total=2000)
        self.assertIn('width:0.05%', html)
        self.assertEqual(self.render([{}], total=0), ['—'])


if __name__ == '__main__':
    unittest.main()
