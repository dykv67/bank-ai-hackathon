"""Exercise the local Vosk installer without contacting external services."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import wave
from zipfile import ZipFile

import voice


class LocalVoiceTest(unittest.TestCase):
    def test_installs_local_zip_and_preserves_existing_model(self):
        with TemporaryDirectory() as work:
            folder = Path(work)
            archive = folder / "offline.zip"
            target = folder / "target"
            with ZipFile(archive, "w") as bundle:
                bundle.writestr(f"{voice.MODEL_PREFIX}/am/final.mdl", b"fixture")
                bundle.writestr(f"{voice.MODEL_PREFIX}/conf/mfcc.conf", b"fixture")
            self.assertEqual(voice.download(target, source=archive), target)
            archive.unlink()
            self.assertEqual(voice.download(target, source=archive), target)
            self.assertTrue(voice.model_present(target))

    def test_refuses_unsafe_or_incomplete_archives(self):
        for path in ("../outside", f"{voice.MODEL_PREFIX}/../outside",
                     f"{voice.MODEL_PREFIX}/nested:bad", f"{voice.MODEL_PREFIX}/conf/readme.txt"):
            with TemporaryDirectory() as work, self.subTest(path=path):
                folder = Path(work)
                archive = folder / "offline.zip"
                with ZipFile(archive, "w") as bundle:
                    bundle.writestr(path, b"fixture")
                with self.assertRaises(voice.VoiceUnavailable):
                    voice.download(folder / "target", source=archive)
                self.assertFalse((folder / "target").exists())
                self.assertFalse((folder / "outside").exists())

    def test_wav_validation_uses_raw_pcm_and_keeps_transcript_local(self):
        with TemporaryDirectory() as work:
            path = Path(work) / "sample.wav"
            with wave.open(str(path), "wb") as file:
                file.setparams((1, 2, voice.SAMPLE_RATE, 0, "NONE", "not compressed"))
                file.writeframes(b"\0\0" * 1600)
            with patch.object(voice, "transcribe", return_value="условный результат") as recognize:
                self.assertEqual(voice.transcribe_wav(path), "условный результат")
                recognize.assert_called_once_with(b"\0\0" * 1600)
