import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class VoiceUiTest(unittest.TestCase):
    def test_voice_draft_and_no_browser_cloud_fallback(self):
        page = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        script = (ROOT / "static" / "chat.js").read_text(encoding="utf-8")
        guard = (ROOT / "security.py").read_text(encoding="utf-8")
        self.assertIn('id="voice-input"', page)
        self.assertIn('id="voice-output" disabled', page)
        self.assertIn("voiceDraftOrigin ? null : activeVersion", script)
        self.assertNotIn("webkitSpeechRecognition", script)
        self.assertNotIn("window.speechSynthesis", script)
        self.assertIn("microphone=()", guard)
        self.assertIn("frame-src 'none'", guard)

    def test_native_voice_constraints(self):
        manifest = (ROOT / "android" / "AndroidManifest.xml").read_text(encoding="utf-8")
        activity = (ROOT / "android" / "src" / "BankActivity.java").read_text(encoding="utf-8")
        self.assertIn("android.permission.RECORD_AUDIO", manifest)
        self.assertIn("createOnDeviceSpeechRecognizer", activity)
        self.assertNotIn("SpeechRecognizer.createSpeechRecognizer", activity)
        self.assertIn("!voice.isNetworkConnectionRequired()", activity)
        self.assertIn("void onPause()", activity)
        self.assertIn("id.equals(activeMic)", activity)
        self.assertIn("frame-src 'none'", activity)

    def test_voice_callback_behavior(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js is needed for the isolated JavaScript behavior check")
        result = subprocess.run([node, str(ROOT / "tests" / "voice_behavior.cjs")],
                                cwd=ROOT, capture_output=True, text=True,
                                encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
