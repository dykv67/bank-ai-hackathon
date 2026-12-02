"""Experimental, local hashed-feature MLP. Never authorizes bank actions."""
import argparse
import hashlib
from pathlib import Path
import json
from zipfile import ZipFile

import numpy as np

from model.benchmark import corpus, report
from model.features import features
from model.intent import dataset, dataset_hash, fit, load

WIDTH, HIDDEN, SEED, VERSION = 1024, 48, 30417, "hashed-relu-1"
ROOT = Path(__file__).parent
ARTIFACT = ROOT / "local" / "neural-v1.2.npz"


def training_hash():
    sources = (ROOT / "features.py", ROOT / "corpus" / "analysis_train.txt",
               ROOT / "corpus" / "analysis_dev.txt")
    return hashlib.sha256(dataset_hash().encode() + b"\0".join(p.read_bytes() for p in sources)).hexdigest()


def vector(text):
    row = np.zeros(WIDTH, dtype=np.float32)
    for feature, value in features(text).items():
        hashed = int.from_bytes(hashlib.blake2b(feature.encode(), digest_size=8).digest(), "little")
        row[hashed % WIDTH] += value if hashed & (1 << 63) else -value
    return row


def probabilities(x, weights):
    w1, b1, w2, b2 = weights
    hidden = np.maximum(0, x @ w1 + b1)
    logits = hidden @ w2 + b2
    exps = np.exp(logits - logits.max(axis=-1, keepdims=True))
    return hidden, exps / exps.sum(axis=-1, keepdims=True)


def classify(x, weights, labels, threshold, margin):
    _, scores = probabilities(x, weights)
    ordered = np.argsort(scores)
    first, second = ordered[-1], ordered[-2]
    refused = scores[first] < threshold or scores[first] - scores[second] < margin
    return ("other" if refused else labels[first]), bool(refused)


def train(train_rows, dev_rows):
    xs = np.asarray([vector(text) for _, text in train_rows])
    labels = sorted({label for label, _ in train_rows})
    ys = np.asarray([labels.index(label) for label, _ in train_rows])
    rng = np.random.default_rng(SEED)
    weights = [
        rng.normal(0, .055, (WIDTH, HIDDEN)).astype(np.float32), np.zeros(HIDDEN, dtype=np.float32),
        rng.normal(0, .1, (HIDDEN, len(labels))).astype(np.float32), np.zeros(len(labels), dtype=np.float32),
    ]
    dev = {text: vector(text) for _, text in dev_rows}
    best = None
    for epoch in range(120):
        indices = rng.permutation(len(xs))
        for start in range(0, len(xs), 32):
            batch = indices[start:start + 32]
            x = xs[batch]
            hidden, scores = probabilities(x, weights)
            scores[np.arange(len(batch)), ys[batch]] -= 1
            scores /= len(batch)
            error = (scores @ weights[2].T) * (hidden > 0)
            gradients = [x.T @ error, error.sum(axis=0), hidden.T @ scores, scores.sum(axis=0)]
            for param, gradient in zip(weights, gradients):
                param -= .42 * (gradient + .0002 * param)
        if epoch in {39, 79, 119}:
            for threshold in (.34, .42, .50, .58):
                for margin in (.08, .14, .20):
                    result = report(dev_rows, lambda text: classify(dev[text], weights, labels, threshold, margin))
                    value = result["macro_f1"] + .18 * result["unknown_recall"]
                    if best is None or value > best[0]:
                        best = (value, threshold, margin, [item.copy() for item in weights])
    _, threshold, margin, saved = best
    ARTIFACT.parent.mkdir(exist_ok=True)
    np.savez(ARTIFACT, w1=saved[0], b1=saved[1], w2=saved[2], b2=saved[3],
             labels=np.asarray(labels), version=VERSION, fingerprint=training_hash(),
             threshold=threshold, margin=margin)


def load_candidate():
    if ARTIFACT.stat().st_size > 1_000_000:
        raise ValueError("Unexpected neural artifact size")
    with ZipFile(ARTIFACT) as bundle:
        names = {member.filename for member in bundle.infolist()}
        expected = {key + ".npy" for key in ("w1", "b1", "w2", "b2", "labels", "version",
                                               "fingerprint", "threshold", "margin")}
        if names != expected or len(bundle.infolist()) != len(expected) or sum(
                member.file_size for member in bundle.infolist()) > 1_000_000:
            raise ValueError("Unexpected neural artifact members")
    with np.load(ARTIFACT, allow_pickle=False) as archive:
        if archive["version"].item() != VERSION or archive["fingerprint"].item() != training_hash():
            raise ValueError("Neural artifact does not match the feature and corpus versions")
        labels = archive["labels"].tolist()
        parameters = [archive[name] for name in ("w1", "b1", "w2", "b2")]
        expected = [(WIDTH, HIDDEN), (HIDDEN,), (HIDDEN, len(labels)), (len(labels),)]
        if len(labels) < 2 or [array.shape for array in parameters] != expected:
            raise ValueError("Unexpected neural weight shape")
        if not all(np.isfinite(array).all() for array in parameters):
            raise ValueError("Non-finite neural parameters")
        threshold, margin = float(archive["threshold"]), float(archive["margin"])
    return lambda text: classify(vector(text), parameters, labels, threshold, margin)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["train", "evaluate"])
    options = parser.parse_args()
    base_rows = dataset(include_test=False)
    train_rows = [(label, text) for split, label, text in base_rows if split == "train"] + list(corpus("analysis_train"))
    dev_rows = [(label, text) for split, label, text in base_rows if split == "dev"] + list(corpus("analysis_dev"))
    if options.command == "train":
        train(train_rows, dev_rows)
    models = {"v1.1.1": load().classify, "linear_experiment": fit(train_rows, 18).classify,
              "neural_experiment": load_candidate()}
    results = {"train": len(train_rows), "dev": len(dev_rows), "artifact_bytes": ARTIFACT.stat().st_size}
    for name in ("test", "final", "voice", "analysis_holdout"):
        rows = list(corpus(name))
        results[name] = {model: report(rows, classifier) for model, classifier in models.items()}
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
