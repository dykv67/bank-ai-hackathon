import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class VoiceUiTest(unittest.TestCase):
    def test_web_chat_exposes_voice_input_and_speech_output(self):
        page = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        script = (ROOT / "static" / "chat.js").read_text(encoding="utf-8")
        styles = (ROOT / "static" / "styles.css").read_text(encoding="utf-8")
        self.assertIn('id="voice-input"', page)
        self.assertIn('id="voice-status"', page)
        self.assertIn('id="voice-output"', page)
        self.assertNotIn("webkitSpeechRecognition", script)
        self.assertIn("onDeviceVoice", script)
        self.assertIn("speechSynthesis", script)
        self.assertIn("window.formaVoiceEvent", script)
        self.assertIn("MediaRecorder", script)
        self.assertIn("OfflineAudioContext", script)
        self.assertIn("/api/voice", script)
        self.assertIn(".voice-button", styles)
        self.assertIn(".voice-status", styles)
        guard = (ROOT / "security.py").read_text(encoding="utf-8")
        self.assertIn("microphone=(self)", guard)
        self.assertIn("MAX_VOICE_BODY", guard)
        app = (ROOT / "app.py").read_text(encoding="utf-8")
        self.assertIn('@app.post("/api/voice")', app)
        self.assertIn("transcribe", app)
        self.assertTrue((ROOT / "voice.py").is_file())

    def test_android_shell_bridges_system_speech(self):
        manifest = (ROOT / "android" / "AndroidManifest.xml").read_text(encoding="utf-8")
        activity = (ROOT / "android" / "src" / "BankActivity.java").read_text(encoding="utf-8")
        self.assertIn("android.permission.RECORD_AUDIO", manifest)
        self.assertIn("android.speech.RecognitionService", manifest)
        self.assertIn('"FormaVoice"', activity)
        self.assertIn("SpeechRecognizer", activity)
        self.assertIn("TextToSpeech", activity)
        self.assertIn("onRequestPermissionsResult", activity)

    def test_generated_assets_include_voice_changes(self):
        script = (ROOT / "static" / "chat.js").read_text(encoding="utf-8")
        # Voice output must never bypass the existing confirmation flow.
        self.assertIn("submitDraft();", script)
        self.assertIn("speakReply(speechSummary(reply));", script)
        self.assertNotIn("voiceConfirm", script)
