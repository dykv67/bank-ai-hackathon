"""Offline Russian speech recognition for consented local PCM recordings."""
import json
import os
import re
import struct
import wave
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from threading import Lock
from tempfile import TemporaryDirectory
from urllib.error import URLError
from urllib.parse import urlsplit

MODEL_URL = "https://alphacephei.com/vosk/models/vosk-model-small-ru-0.22.zip"
ROOT = Path(__file__).parent / "model"
DEFAULT_MODEL = ROOT / "local" / "vosk-ru"
SAMPLE_RATE = 16000
_model = None
_recognition = Lock()
MAX_SECONDS = 20
MAX_ARCHIVE = 100 * 1024 * 1024
MAX_EXTRACTED = 250 * 1024 * 1024
MODEL_PREFIX = Path(MODEL_URL).stem


class OfficialModelRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        target = urlsplit(new_url)
        if target.scheme != "https" or target.netloc != urlsplit(MODEL_URL).netloc:
            raise VoiceUnavailable("Ссылка на модель перенаправлена за пределы официального сервера.")
        return super().redirect_request(request, fp, code, message, headers, new_url)


class VoiceUnavailable(RuntimeError):
    """The local recognition model is missing or cannot be loaded."""


def model_directory():
    return Path(os.environ.get("VOSK_MODEL", DEFAULT_MODEL))


def model_present(folder):
    return (folder / "am" / "final.mdl").is_file() and (folder / "conf" / "mfcc.conf").is_file()


def download(directory=None, *, source=None):
    """Install the official Vosk archive online or from an existing local copy."""
    target = Path(directory) if directory else model_directory()
    if model_present(target):
        return target
    if target.exists():
        raise VoiceUnavailable("Каталог модели уже существует. Проверьте его содержимое.")
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent) as folder:
        temporary = Path(folder)
        archive = Path(source) if source else temporary / "model.zip"
        if source is None:
            try:
                opener = urllib.request.build_opener(OfficialModelRedirects())
                with opener.open(MODEL_URL, timeout=20) as response, archive.open("wb") as output:
                    received = 0
                    while block := response.read(64 * 1024):
                        received += len(block)
                        if received > MAX_ARCHIVE:
                            raise VoiceUnavailable("Размер загрузки модели превышает установленное ограничение.")
                        output.write(block)
            except (URLError, TimeoutError, OSError) as error:
                raise VoiceUnavailable(
                    "Не удалось получить модель с официального сервера. "
                    "Проверьте сеть или установите локальную копию командой voice install.") from error
        try:
            if archive.stat().st_size > MAX_ARCHIVE:
                raise VoiceUnavailable("Архив модели превышает допустимый размер.")
            with zipfile.ZipFile(archive) as bundle:
                members = bundle.infolist()
                if len(members) > 2048 or sum(member.file_size for member in members) > MAX_EXTRACTED:
                    raise VoiceUnavailable("Архив модели превышает допустимый размер.")
                names = set()
                for member in members:
                    path = PurePosixPath(member.filename)
                    if (not path.parts or path.parts[0] != MODEL_PREFIX or ".." in path.parts
                            or any(not re.fullmatch(r"[a-zA-Z0-9_.-]+", part) for part in path.parts)
                            or path.as_posix().casefold() in names
                            or (member.external_attr >> 16) & 0o170000 not in (0, 0o040000, 0o100000)):
                        raise VoiceUnavailable("Архив модели содержит недопустимый путь.")
                    names.add(path.as_posix().casefold())
                bundle.extractall(temporary)
        except (zipfile.BadZipFile, OSError, RuntimeError) as error:
            if isinstance(error, VoiceUnavailable):
                raise
            raise VoiceUnavailable("Не удалось прочитать ZIP с официальной моделью Vosk.") from error
        unpacked = temporary / MODEL_PREFIX
        if not model_present(unpacked):
            raise VoiceUnavailable("В архиве отсутствуют обязательные файлы официальной модели Vosk.")
        if target.exists():
            raise VoiceUnavailable("Каталог модели уже существует. Сохранена текущая версия.")
        unpacked.rename(target)
    return target


def load_model():
    global _model
    if _model is not None:
        return _model
    directory = model_directory()
    if not model_present(directory):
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
    try:
        relative = os.path.relpath(value)
    except ValueError:
        relative = value  # The model can be on another Windows drive.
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


def transcribe_wav(path):
    try:
        with wave.open(str(path), "rb") as wav:
            if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, SAMPLE_RATE):
                raise VoiceUnavailable("Требуется WAV с монофоническим PCM 16 бит, 16 кГц.")
            if not 0 < wav.getnframes() <= SAMPLE_RATE * MAX_SECONDS:
                raise VoiceUnavailable("Длительность WAV должна быть больше нуля и не превышать 20 секунд.")
            pcm = wav.readframes(wav.getnframes())
    except (OSError, EOFError, wave.Error, struct.error) as error:
        raise VoiceUnavailable("Не удалось прочитать WAV.") from error
    return transcribe(pcm)


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("download")
    install = sub.add_parser("install")
    install.add_argument("archive")
    sub.add_parser("check")
    wav = sub.add_parser("transcribe")
    wav.add_argument("file")
    args = parser.parse_args()
    try:
        if args.command == "check":
            load_model()
            print("Локальная модель распознавания загружена.")
        elif args.command == "transcribe":
            print(transcribe_wav(args.file))
        else:
            target = download(source=getattr(args, "archive", None))
            print(f"Модель распознавания: {target}")
    except VoiceUnavailable as error:
        parser.exit(1, str(error) + "\n")


if __name__ == "__main__":
    main()
