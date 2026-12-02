"""Compare the text routers without granting them access to any banking tools."""
import argparse
import json

import business
from model.benchmark import corpus, report
from model.business_intent import load as load_analytics
from model.intent import load
from model.requests import normalize, parse_message


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--full", action="store_true", help="Include confusion matrices and individual errors")
    full = parser.parse_args().full
    model = load()

    def route(text, learned):
        analysis = business.intent(normalize(text), "", learned=learned)
        command = parse_message(text, model)
        label = analysis or command.intent.value
        if label in {"confirm", "cancel", "account", "clarify"}:
            label = "other"
        return label, label == "other"

    comparisons = {
        "legacy_model": model.classify,
        "v120_router": lambda text: route(text, False),
        "v121_router": lambda text: route(text, True),
    }
    output = {"analytic_gate": {"threshold": load_analytics().threshold, "margin": load_analytics().margin}}
    for split in ("test", "final", "voice", "analysis_holdout", "forma121_holdout"):
        rows = list(corpus(split))
        output[split] = {}
        for label, predict in comparisons.items():
            output[split][label] = report(rows, predict)
            if not full:
                for key in ("errors", "confusion", "per_class"):
                    output[split][label].pop(key)
    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
