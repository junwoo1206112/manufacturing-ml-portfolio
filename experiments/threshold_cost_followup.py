"""Locked, isolated synthetic threshold-cost follow-up; does not change app defaults."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path

import numpy as np
import pandas as pd
import joblib
from sklearn.metrics import confusion_matrix, f1_score

from src.data_generator import ManufacturingDataGenerator
from src.quality_predictor import QualityPredictor


ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "evidence" / "threshold-cost-seed20261230-lock.json"
RUN = ROOT / "evidence" / "runs" / "threshold-cost-seed20261230"
SOURCE_FILES = (
    "experiments/threshold_cost_followup.py",
    "src/data_generator.py",
    "src/quality_predictor.py",
    "src/config.py",
)
SEED = 20261230
THRESHOLDS = (0.20, 0.30, 0.40, 0.47, 0.50, 0.60, 0.70)
COST_RATIOS = (5, 10)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def source_hashes() -> dict[str, str]:
    return {name: sha((ROOT / name).read_bytes()) for name in SOURCE_FILES}


def data_and_split() -> tuple[pd.DataFrame, dict[str, list[int]], str]:
    data = ManufacturingDataGenerator(seed=SEED).generate(5000)
    if len(data) != 5000 or data["timestamp"].isna().any():
        raise ValueError("Dataset size or timestamps changed")
    order = data.sort_values("timestamp").index.tolist()
    split = {"train": order[:3500], "validation": order[3500:4250], "test": order[4250:]}
    digest = sha(data.to_csv(index=False, lineterminator="\n").encode("utf-8"))
    return data, split, digest


def summarize(y: np.ndarray, probabilities: np.ndarray, threshold: float) -> dict:
    predicted = (probabilities >= threshold).astype(int)
    tn, fp, fn, tp = (int(x) for x in confusion_matrix(y, predicted, labels=[0, 1]).ravel())
    normal, defect = tn + fp, fn + tp
    return {
        "threshold": round(float(threshold), 4),
        "n": normal + defect,
        "normal": normal,
        "defect": defect,
        "tn": tn,
        "fp": fp,
        "fn": fn,
        "tp": tp,
        "false_alarm_rate": fp / normal if normal else None,
        "miss_rate": fn / defect if defect else None,
        "alert_precision": tp / (tp + fp) if tp + fp else None,
        "recall": tp / defect if defect else None,
        "review_count": fp + tp,
    }


def lock() -> None:
    if LOCK.exists():
        raise FileExistsError(f"Lock already exists: {LOCK}")
    data, split, digest = data_and_split()
    old_rows = ROOT / "data" / "manufacturing_data.csv"
    exact_overlap = None
    if old_rows.exists():
        old = pd.read_csv(old_rows)
        fields = ["temperature", "pressure", "vibration", "humidity", "cycle_time", "is_defective"]
        left = pd.util.hash_pandas_object(data[fields], index=False)
        right = set(pd.util.hash_pandas_object(old[fields], index=False).tolist())
        exact_overlap = int(left.isin(right).sum())
    if exact_overlap not in (0, None):
        raise ValueError(f"Existing synthetic row overlap: {exact_overlap}")
    payload = {
        "purpose": "new synthetic threshold-cost follow-up; not independent real factory data",
        "seed": SEED,
        "rows": 5000,
        "dataset_csv_sha256": digest,
        "split_index_sha256": {key: sha(json.dumps(value).encode()) for key, value in split.items()},
        "split_sizes": {key: len(value) for key, value in split.items()},
        "old_data_exact_feature_label_overlap": exact_overlap,
        "source_hashes": source_hashes(),
        "threshold_candidates": THRESHOLDS,
        "false_negative_to_false_positive_cost_ratios": COST_RATIOS,
        "source_commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
    }
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    LOCK.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Locked {len(data)} synthetic rows: {digest}")


def run() -> None:
    if RUN.exists():
        raise FileExistsError(f"Run already exists: {RUN}")
    locked = json.loads(LOCK.read_text(encoding="utf-8"))
    data, split, digest = data_and_split()
    if digest != locked["dataset_csv_sha256"] or source_hashes() != locked["source_hashes"]:
        raise ValueError("Data or source changed after lock")
    if {key: sha(json.dumps(value).encode()) for key, value in split.items()} != locked["split_index_sha256"]:
        raise ValueError("Split changed after lock")
    predictor = QualityPredictor()
    x, y = predictor.prepare_data(data)
    for name in ("train", "validation", "test"):
        if set(y.loc[split[name]].unique()) != {0, 1}:
            raise ValueError(f"Both classes required in {name}")
    predictor._fit_with_sample_weight(x.loc[split["train"]], y.loc[split["train"]])
    val_y = y.loc[split["validation"]].to_numpy(dtype=int)
    val_p = predictor.model.predict_proba(x.loc[split["validation"]])[:, 1]
    test_y = y.loc[split["test"]].to_numpy(dtype=int)
    test_p = predictor.model.predict_proba(x.loc[split["test"]])[:, 1]
    f1_threshold = predictor._tune_threshold(val_y, val_p)
    selected = {"f1": f1_threshold}
    val_counts = {}
    for ratio in COST_RATIOS:
        candidates = [(summarize(val_y, val_p, t)["fp"] + ratio * summarize(val_y, val_p, t)["fn"], -t, t) for t in THRESHOLDS]
        _, _, chosen = min(candidates)
        selected[f"fn_cost_{ratio}"] = chosen
        val_counts[f"fn_cost_{ratio}"] = {"threshold": chosen, "weighted_cost": min(candidates)[0]}
    results = {name: summarize(test_y, test_p, t) for name, t in selected.items()}
    results["f1"]["validation_f1"] = float(f1_score(val_y, val_p >= f1_threshold))
    for ratio in COST_RATIOS:
        for item in results.values():
            item[f"test_cost_fn_{ratio}"] = item["fp"] + ratio * item["fn"]
    RUN.mkdir(parents=True)
    joblib.dump(predictor.model, RUN / "model.joblib")
    raw = pd.DataFrame({"row_index": split["test"], "truth": test_y, "probability": test_p})
    raw.to_csv(RUN / "test_predictions.csv", index=False, float_format="%.12g", lineterminator="\n")
    summary = {"lock_sha256": sha(LOCK.read_bytes()), "source_commit": locked["source_commit"], "validation_choice": val_counts, "test_results": results, "raw_predictions_sha256": sha((RUN / "test_predictions.csv").read_bytes()), "model_artifact_sha256": sha((RUN / "model.joblib").read_bytes())}
    (RUN / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("lock", "run"))
    args = parser.parse_args()
    {"lock": lock, "run": run}[args.action]()
