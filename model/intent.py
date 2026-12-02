"""Train a small local multiclass linear model on authored Russian requests."""
import argparse
import hashlib
import json
import math
import random
from collections import Counter
from pathlib import Path

from model.benchmark import CORPUS, corpus, report
from model.features import features

ROOT = Path(__file__).parent
ARTIFACT = ROOT / "local" / "intent.json"
DATASET = ROOT / "examples.tsv"
VERSION = 4


def dataset_hash():
    sources = (DATASET, CORPUS / "train.txt", CORPUS / "dev.txt", ROOT / "features.py")
    content = "\n".join(p.read_text(encoding="utf-8") for p in sources)
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def dataset(include_test=True):
    rows = []
    seen = set()
    families = {}
    for line in DATASET.read_text(encoding="utf-8").splitlines():
        split, label, family, variants = line.split("\t")
        assert families.setdefault(family, split) == split
        if split != "test":
            rows.extend((split, label, phrase) for phrase in variants.split("|"))
    for split in ("train", "dev", "test") if include_test else ("train", "dev"):
        rows.extend((split, label, phrase) for label, phrase in corpus(split))
    for _, _, text in rows:
        key = " ".join(text.casefold().replace("ё", "е").split()).rstrip(".?!")
        if key in seen:
            raise ValueError(f"Дублирующийся пример: {text}")
        seen.add(key)
    return rows


class Classifier:
    def __init__(self, weights, threshold=.32, margin=.075):
        self.weights = weights
        self.threshold = threshold
        self.margin = margin

    def scores(self, text):
        row = features(text)
        ranked = sorted(
            ((label, sum(value*row.get(key, 0) for key, value in weights.items()))
             for label, weights in self.weights.items()),
            key=lambda item: (-item[1], item[0]),
        )
        top = ranked[0][1]
        scores = [math.exp(3 * (value - top)) for _, value in ranked]
        scale = sum(scores)
        return ranked[0][0], scores[0]/scale, (scores[0]-scores[1])/scale

    def classify(self, text):
        label, confidence, margin = self.scores(text)
        rejected = confidence < self.threshold or margin < self.margin
        return ("other" if rejected else label), rejected

    def predict(self, text):
        return self.classify(text)[0]


def fit(examples, epochs):
    rows = [(label, features(text)) for label, text in examples]
    labels = sorted({label for label, _ in rows})
    weights = {label: Counter() for label in labels}
    averages = {label: Counter() for label in labels}
    rng = random.Random(4809)
    for _ in range(epochs):
        rng.shuffle(rows)
        for label, row in rows:
            scores = {name: sum(value*weights[name][key] for key, value in row.items()) for name in labels}
            rival = max((name for name in labels if name != label), key=scores.get)
            step = min(.6, max(0, (1-scores[label]+scores[rival])/2))
            if step:
                for key, value in row.items():
                    weights[label][key] += step*value
                    weights[rival][key] -= step*value
        for label in labels:
            averages[label].update(weights[label])
    return Classifier({label: {key: v/epochs for key, v in row.items()} for label, row in averages.items()})


def train():
    rows = dataset(include_test=False)
    training = [(label, text) for split, label, text in rows if split == "train"]
    validation = [(label, text) for split, label, text in rows if split == "dev"]
    best = None
    for epochs in (8, 18):
        model = fit(training, epochs)
        scored = [(expected, *model.scores(text)) for expected, text in validation]
        # Preserve the prior release's confidence and separation floors.
        for threshold in (.35, .40, .45):
            for margin in (.125, .16, .20):
                answers = {text: (label if score >= threshold and gap >= margin else "other",
                                  score < threshold or gap < margin)
                           for (_, text), (_, label, score, gap) in zip(validation, scored)}
                metrics = report(validation, answers.__getitem__)
                # Prioritize balanced quality, with an explicit penalty for accepting out-of-domain requests.
                value = metrics["macro_f1"] + .18 * metrics["unknown_recall"]
                candidate = (value, threshold, margin, -epochs)
                if best is None or candidate > best[0]:
                    best = (candidate, model)
    (_, threshold, margin, _), model = best
    model.threshold, model.margin = threshold, margin
    return model


def load():
    if ARTIFACT.exists():
        try:
            data = json.loads(ARTIFACT.read_text(encoding="utf-8"))
            if data.get("version") == VERSION and data.get("dataset_hash") == dataset_hash():
                return Classifier(data["weights"], data["threshold"], data["margin"])
        except (UnicodeDecodeError, json.JSONDecodeError):
            pass
    return train()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["train", "evaluate"])
    command = parser.parse_args().command
    rows = dataset()
    if command == "train":
        model = train()
        ARTIFACT.parent.mkdir(exist_ok=True)
        ARTIFACT.write_text(json.dumps({"version": VERSION, "dataset_hash": dataset_hash(),
                                       "weights": model.weights, "threshold": model.threshold,
                                       "margin": model.margin}, ensure_ascii=False), encoding="utf-8")
    else:
        model = load()
    split = "dev" if command == "train" else "test"
    metrics = report([(label, text) for part, label, text in rows if part == split], model.classify)
    print(f"{split} n={metrics['size']}, accuracy={metrics['accuracy']:.3f}, macro-F1={metrics['macro_f1']:.3f}, "
          f"refusal={metrics['refusal_rate']:.3f}, threshold={model.threshold}, margin={model.margin}")
    for label, row in metrics["per_class"].items():
        print(f"{label}: precision={row['precision']:.3f} recall={row['recall']:.3f} F1={row['f1']:.3f}")


if __name__ == "__main__":
    main()
