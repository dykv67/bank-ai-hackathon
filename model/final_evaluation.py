"""Report model quality on an independent, frozen acceptance corpus."""
import json

from model.benchmark import corpus, report
from model.intent import load


if __name__ == "__main__":
    print(json.dumps(report(list(corpus("final")), load().classify), ensure_ascii=False, indent=2))
