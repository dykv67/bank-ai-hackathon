import unittest
from collections import Counter

from model.benchmark import corpus, report
from model.intent import load


class VoiceIntentTest(unittest.TestCase):
    def test_voice_holdout_keeps_actionable_intents(self):
        rows = list(corpus("voice"))
        self.assertEqual(len(rows), 27)
        labels = Counter(label for label, _ in rows)
        self.assertEqual(set(labels), {"search", "repeat", "forecast", "why", "new", "clarify", "cancel", "other"})
        metrics = report(rows, load().classify)
        self.assertGreaterEqual(metrics["accuracy"], .85)
        self.assertGreaterEqual(metrics["macro_f1"], .85)
        self.assertLessEqual(metrics["refusal_rate"], .15)


if __name__ == "__main__":
    unittest.main()
