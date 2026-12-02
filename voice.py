"""Offline Russian speech recognition used when a browser's Web Speech API is unavailable."""
import json
import os
import urllib.request
import zipfile
from pathlib import Path

MODEL_URL = "https://alphacephei.com/vosk/models/vosk-model-small-ru-0.22.zip"
ROOT = Path(__file__).parent / "model"
DEFAULT_MODEL = ROOT / "local" / "vosk-ru"
SAMPLE_RATE = 16000
_model = None


class VoiceUnavailable(RuntimeError):
    """The local recognition model is missing or cannot be loaded."""


def model_directory():
    return Path(os.environ.get("VOSK_MODEL", DEFAULT_MODEL))


def download(directory=None):
    """Download the small Russian Vosk model once into the ignored local folder."""
    target = Path(directory) if directory else model_directory()
    if (target / "am").is_dir() and (target / "conf").is_dir():
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    archive = target.with_suffix(".zip")
    urllib.request.urlretrieve(MODEL_URL, archive)
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(target.parent)
    extracted = target.parent / Path(MODEL_URL).stem
    if extracted != target:
        if target.exists():
            raise VoiceUnavailable(f"Не удалось заменить каталог модели: {target}")
        extracted.rename(target)
    archive.unlink(missing_ok=True)
    return target


def load_model():
    global _model
    if _model is not None:
        return _model
    directory = model_directory()
    if not directory.is_dir():
        raise VoiceUnavailable(
            "Локальная модель распознавания не найдена. "
            "Выполните: python -B -m voice download"
        )
    try:
        from vosk import Model, SetLogLevel
    except ImportError as error:
        raise VoiceUnavailable("Установите зависимость vosk из requirements.txt.") from error
    SetLogLevel(-1)
    _model = Model(model_path(directory))
    return _model


def model_path(directory):
    """Vosk's native loader cannot open some non-ASCII absolute Windows paths."""
    value = str(directory)
    if value.isascii():
        return value
    relative = os.path.relpath(value)
    if relative.isascii():
        return relative
    if os.name == "nt":
        import ctypes
        buffer = ctypes.create_unicode_buffer(32768)
        if ctypes.windll.kernel32.GetShortPathNameW(value, buffer, len(buffer)) and buffer.value.isascii():
            return buffer.value
    return value


def transcribe(pcm):
    """Transcribe signed 16-bit little-endian mono PCM at 16 kHz."""
    if not pcm:
        return ""
    try:
        from vosk import KaldiRecognizer
    except ImportError as error:
        raise VoiceUnavailable("Установите зависимость vosk из requirements.txt.") from error
    recognizer = KaldiRecognizer(load_model(), SAMPLE_RATE)
    recognizer.SetWords(False)
    completed = recognizer.AcceptWaveform(bytes(pcm))
    payload = recognizer.Result() if completed else recognizer.FinalResult()
    return str(json.loads(payload).get("text", "")).strip()


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["download"], nargs="?", default="download")
    parser.parse_args()
    target = download()
    print(f"Модель распознавания: {target}")


if __name__ == "__main__":
    main()
