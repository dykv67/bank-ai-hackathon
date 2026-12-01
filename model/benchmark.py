"""Evaluate a local classifier on the frozen authored test corpus."""
import argparse
import json
import subprocess
import tempfile
from collections import Counter
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).parent
CORPUS = ROOT / "corpus"


def corpus(split):
    label = None
    for line in (CORPUS / f"{split}.txt").read_text(encoding="utf-8").splitlines():
        if line.startswith("[") and line.endswith("]"):
            label = line[1:-1]
        elif line.strip():
            for phrase in line.split("|"):
                yield label, phrase.strip()


def report(rows, classifier):
    matrix = {}
    counts = Counter(expected for expected, _ in rows)
    mistakes = []
    rejected = 0
    for expected, text in rows:
        result, refused = classifier(text)
        matrix.setdefault(expected, Counter())[result] += 1
        rejected += refused
        if result != expected:
            mistakes.append({"expected": expected, "predicted": result, "text": text})
    labels = sorted(counts)
    metrics = {}
    for label in labels:
        tp = matrix[label][label]
        total_predicted = sum(row[label] for row in matrix.values())
        precision = tp / total_predicted if total_predicted else 0
        recall = tp / counts[label]
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0
        metrics[label] = {"precision": precision, "recall": recall, "f1": f1}
    return {
        "size": len(rows), "distribution": dict(counts),
        "accuracy": sum(matrix[label][label] for label in labels) / len(rows),
        "macro_f1": sum(row["f1"] for row in metrics.values()) / len(labels),
        "refusal_rate": rejected / len(rows),
        "unknown_recall": metrics["other"]["recall"],
        "per_class": metrics, "confusion": matrix, "errors": mistakes,
    }


def baseline(revision):
    repository = ROOT.parent
    def read(name):
        return subprocess.check_output(["git", "show", f"{revision}:model/{name}"], cwd=repository)

    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        code = read("intent.py")
        (root / "examples.tsv").write_bytes(read("examples.tsv"))
        module = ModuleType("baseline")
        module.__file__ = str(root / "intent.py")
        exec(compile(code, module.__file__, "exec"), module.__dict__)
        model = module.train()
        rows = module.dataset()

    def classify(text):
        vector = model.vector(module.grams(text))
        scores = {}
        for label, row in model.rows:
            score = sum(w*row.get(g, 0) for g, w in vector.items())
            scores[label] = max(score, scores.get(label, 0))
        for label, centre in model.centroids.items():
            score = sum(w*centre.get(g, 0) for g, w in vector.items())
            scores[label] = (1-model.centroid_weight)*scores[label] + model.centroid_weight*score
        high, low = sorted(scores.values(), reverse=True)[:2]
        return model.predict(text), high < model.threshold or high-low < model.margin

    sizes = {split: dict(Counter(label for part, label, _ in rows if part == split))
             for split in ("train", "dev")}
    sizes["test"] = dict(Counter(label for label, _ in corpus("test")))
    return classify, sizes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", help="Git revision of the stage 3.1 model")
    args = parser.parse_args()
    if args.baseline:
        classify, sizes = baseline(args.baseline)
    else:
        from model.intent import dataset, load
        model = load()
        classify = model.classify
        sizes = {split: dict(Counter(label for part, label, _ in dataset() if part == split))
                 for split in ("train", "dev", "test")}
    result = report(list(corpus("test")), classify)
    if sizes:
        result["splits"] = sizes
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
