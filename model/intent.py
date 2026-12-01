"""Supervised character n-gram nearest-neighbour model, trained entirely on team examples."""
import argparse
import hashlib
import json
import math
import re
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).parent
ARTIFACT = ROOT / "local" / "intent.json"
DATASET = ROOT / "examples.tsv"


def dataset_hash():
    return hashlib.sha256(DATASET.read_text(encoding="utf-8").encode("utf-8")).hexdigest()


def dataset():
    rows = []
    families = {}
    seen = set()
    for line in DATASET.read_text(encoding="utf-8").splitlines():
        split, label, family, variants = line.split("\t")
        assert families.setdefault(family, split) == split
        for phrase in variants.split("|"):
            assert phrase.casefold() not in seen
            seen.add(phrase.casefold())
            rows.append((split, label, phrase))
    return rows


def grams(text):
    words = re.findall(r"[а-яa-z0-9]+", text.casefold().replace("ё", "е"))
    return {word[i:i+n] for w in words for word in ["^" + w + "$"]
            for n in (2, 3, 4) for i in range(len(word)-n+1)}


class Classifier:
    def __init__(self, examples):
        self.examples = examples
        features = [grams(phrase) for _, phrase in examples]
        counts = Counter(g for row in features for g in row)
        self.weights = {g: 1 + math.log((len(features)+1)/(count+1)) for g, count in counts.items()}
        self.rows = [(label, self.vector(f)) for (label, _), f in zip(examples, features)]
        totals = {}
        for label, row in self.rows:
            totals.setdefault(label, Counter()).update(row)
        self.centroids = {}
        for label, total in totals.items():
            norm = math.sqrt(sum(w*w for w in total.values()))
            self.centroids[label] = {g: w/norm for g, w in total.items()}
        self.centroid_weight = .5
        self.threshold = .3
        self.margin = .06

    def vector(self, features):
        weights = {g: self.weights[g] for g in features if g in self.weights}
        norm = math.sqrt(sum(w*w for w in weights.values())) or 1
        return {g: w/norm for g, w in weights.items()}

    def predict(self, text):
        v = self.vector(grams(text))
        scores = {}
        for label, row in self.rows:
            score = sum(w*row.get(g, 0) for g, w in v.items())
            scores[label] = max(score, scores.get(label, 0))
        for label, centre in self.centroids.items():
            similarity = sum(w*centre.get(g, 0) for g, w in v.items())
            scores[label] = (1-self.centroid_weight)*scores[label] + self.centroid_weight*similarity
        first, second = sorted(scores, key=scores.get, reverse=True)[:2]
        if scores[first] < self.threshold or scores[first]-scores[second] < self.margin:
            return "other"
        return first


def evaluate(model, rows):
    pairs = [(label, model.predict(text)) for _, label, text in rows]
    return {label: [sum(a == b == label for a, b in pairs), sum(a == label for a, b in pairs)]
            for label in sorted({a for a, _ in pairs})}


def train():
    rows = dataset()
    model = Classifier([(label, text) for split, label, text in rows if split == "train"])
    dev = [r for r in rows if r[0] == "dev"]
    best = None
    for weight in (0, .5, 1):
        model.centroid_weight = weight
        for threshold in (.15, .20, .25, .30, .35):
            for margin in (.02, .05, .08):
                model.threshold, model.margin = threshold, margin
                metrics = evaluate(model, dev)
                score = sum(c/n for c, n in metrics.values())
                candidate = (score, threshold, margin, weight)
                if best is None or candidate > best:
                    best = candidate
    _, model.threshold, model.margin, model.centroid_weight = best
    return model


def load():
    if not ARTIFACT.exists():
        return train()
    try:
        data = json.loads(ARTIFACT.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        # A local cache made by an older Windows build can be regenerated from TSV.
        return train()
    if data.get("dataset_hash") != dataset_hash():
        return train()
    model = Classifier(data["examples"])
    model.threshold, model.margin = data["threshold"], data["margin"]
    model.centroid_weight = data.get("centroid_weight", 0)
    return model


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["train", "evaluate"])
    command = parser.parse_args().command
    if command == "train":
        model = train()
        ARTIFACT.parent.mkdir(exist_ok=True)
        ARTIFACT.write_text(json.dumps({"examples": model.examples, "threshold": model.threshold,
                                        "margin": model.margin, "centroid_weight": model.centroid_weight,
                                        "dataset_hash": dataset_hash()}, ensure_ascii=False),
                            encoding="utf-8")
    else:
        model = load()
    rows = dataset()
    print("threshold", model.threshold, "margin", model.margin)
    for split in (["dev"] if command == "train" else ["test"]):
        print(split, evaluate(model, [r for r in rows if r[0] == split]))
