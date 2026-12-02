"""Verify that the signed APK includes the current browser bundle, byte for byte."""
import argparse
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("apk", type=Path, nargs="?", default=ROOT / "android/build/bank-beta.apk")
    apk_path = parser.parse_args().apk
    static = ROOT / "static"
    expected = {"assets/" + file.relative_to(static).as_posix(): file for file in static.rglob("*") if file.is_file()}
    with ZipFile(apk_path) as apk:
        actual = {name for name in apk.namelist() if name.startswith("assets/") and not name.endswith("/")}
        if actual != expected.keys():
            parser.error(f"unexpected asset list, missing {sorted(expected.keys() - actual)}, extra {sorted(actual - expected.keys())}")
        for name, file in expected.items():
            if apk.read(name) != file.read_bytes():
                parser.error(f"asset differs from the current source: {name}")
    print(f"{len(expected)} APK resources match static/ byte for byte.")


if __name__ == "__main__":
    main()
