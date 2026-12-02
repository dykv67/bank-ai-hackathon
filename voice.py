"""Offline Russian speech recognition for consented local PCM recordings."""
import json
import os
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from threading import Lock
from tempfile import TemporaryDirectory

MODEL_URL = "https://alphacephei.com/vosk/models/vosk-model-small-ru-0.22.zip"
ROOT = Path(__file__).parent / "model"
DEFAULT_MODEL = ROOT / "local" / "vosk-ru"
SAMPLE_RATE = 16000
_model = None
_recognition = Lock()
MAX_SECONDS = 20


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
    with TemporaryDirectory(dir=target.parent) as folder:
        temporary = Path(folder)
        archive = temporary / "model.zip"
        urllib.request.urlretrieve(MODEL_URL, archive)
        prefix = Path(MODEL_URL).stem
        with zipfile.ZipFile(archive) as bundle:
            members = bundle.infolist()
            if sum(member.file_size for member in members) > 250 * 1024 * 1024:
                raise VoiceUnavailable("Архив модели превышает допустимый размер.")
            for member in members:
                path = PurePosixPath(member.filename)
                if (not path.parts or path.parts[0] != prefix or ".." in path.parts
                        or "\\" in member.filename or (member.external_attr >> 16) & 0o170000 == 0o120000):
                    raise VoiceUnavailable("Архив модели содержит недопустимый путь.")
            bundle.extractall(temporary)
        if target.exists():
            raise VoiceUnavailable("Каталог модели уже существует. Проверьте его содержимое.")
        (temporary / prefix).rename(target)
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
    try:
        _model = Model(model_path(directory))
    except (RuntimeError, ValueError, OSError) as error:
        raise VoiceUnavailable("Локальная модель распознавания повреждена или недоступна.") from error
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
    if len(pcm) % 2 or len(pcm) > SAMPLE_RATE * 2 * MAX_SECONDS:
        raise ValueError("Требуется монофоническая запись PCM S16LE 16 кГц, до 20 секунд.")
    if not _recognition.acquire(blocking=False):
        raise VoiceUnavailable("Распознавание занято. Повторите позже.")
    try:
        try:
            from vosk import KaldiRecognizer
        except ImportError as error:
            raise VoiceUnavailable("Установите зависимость vosk из requirements.txt.") from error
        recognizer = KaldiRecognizer(load_model(), SAMPLE_RATE)
        recognizer.SetWords(False)
        pieces = []
        for start in range(0, len(pcm), 8000):
            if recognizer.AcceptWaveform(pcm[start:start + 8000]):
                pieces.append(json.loads(recognizer.Result()).get("text", ""))
        pieces.append(json.loads(recognizer.FinalResult()).get("text", ""))
        return " ".join(filter(None, pieces))[:200]
    finally:
        _recognition.release()


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["download"], nargs="?", default="download")
    parser.parse_args()
    target = download()
    print(f"Модель распознавания: {target}")


if __name__ == "__main__":
    main()
