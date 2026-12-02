"""Compare the release on frozen authored prompts over local HTTP."""
import argparse
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import sqlite3
import sys
from statistics import median
import tempfile
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from audit import TASKS
from service_support import authorize_payment, cleanup_temporary, start_service
from model.benchmark import corpus, report
from test_stage32 import browser, post


def outcomes(folder, url, rows):
    reverse = {value: key for key, value in TASKS.items()}
    predictions = {}
    for _, text in rows:
        reply = post(url, browser(), message=text)
        explanation = reply.get("explanation")
        if reply.get("explanation_details") or reply["message"].startswith("Пока нет результата для объяснения"):
            label = "why"
        else:
            label = reverse.get(explanation["task"], "other") if explanation else "other"
        predictions[text] = label, label == "other"
    with closing(sqlite3.connect(folder / "bank.sqlite")) as db:
        writes = db.execute("SELECT COUNT(*) FROM write_calls").fetchone()[0]
    if writes:
        raise AssertionError(f"Read-only evaluation unexpectedly issued {writes} writes")
    metrics = report(rows, predictions.__getitem__)
    return {"size": metrics["size"], "accuracy": metrics["accuracy"], "macro_f1": metrics["macro_f1"],
            "unknown_recall": metrics["unknown_recall"], "write_calls": writes}


def latencies(url):
    requests = {
        "search": "Найди последний платёж Север Снаб",
        "forecast": "Хватит ли денег до конца месяца?",
        "what_if": "Если завтра потрачу 130 рублей, что будет с бюджетом?",
        "pulse": "Как дела у моего бизнеса?",
        "calendar": "Автопилот",
    }
    durations = {name: [] for name in (*requests, "confirm")}
    for _ in range(5):
        client = browser()
        for scenario, text in requests.items():
            started = perf_counter()
            reply = post(url, client, message=text)
            durations[scenario].append((perf_counter() - started) * 1000)
            field = {"search": "payment", "forecast": "forecast"}.get(scenario, "analysis")
            if reply[field] is None:
                raise RuntimeError(f"No timed result for {scenario}")
        version = post(url, client, message="Повтори платёж Север Снаб")["preview"]["version"]
        started = perf_counter()
        if authorize_payment(url, client, version)["state"] != "complete":
            raise RuntimeError("The timed payment did not complete")
        durations["confirm"].append((perf_counter() - started) * 1000)
    return {name: round(median(values), 2) for name, values in durations.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timings", action="store_true")
    parser.add_argument("--corpus-json", type=Path, help="Reuse an identical corpus when benchmarking another revision")
    args = parser.parse_args()
    with ExitStack() as cleanup:
        temp = tempfile.TemporaryDirectory()
        cleanup.callback(cleanup_temporary, temp)
        folder = Path(temp.name)
        env = dict(os.environ, BANK_DEMO_DIR=str(folder), MOCK_SIGN_RESULT="accepted")
        env["MOCK_API_URL"] = start_service("mock_api", folder, env, cleanup.callback)
        url = start_service("app", folder, env, cleanup.callback)
        if args.timings:
            result = {"median_ms": latencies(url)}
        else:
            rows = (json.loads(args.corpus_json.read_text(encoding="utf-8")) if args.corpus_json
                    else list(corpus("forma121_holdout")))
            result = outcomes(folder, url, rows)
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
