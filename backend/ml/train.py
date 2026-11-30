"""Train Track A binary baselines from the public UCI Z-Alizadeh Sani extension.

Example (from backend/):
  python -m ml.train --data data/z_alizadeh_extension.xlsx --out artifacts

The default curated feature mapping matches the prototype form. It trains
research-only logistic baselines and writes repeated internal-CV results. It does
not establish clinical validity, calibration, or future-event risk.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import pandas as pd
import sklearn
from sklearn.base import clone
from sklearn.compose import ColumnTransformer
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    accuracy_score,
    average_precision_score,
    brier_score_loss,
    f1_score,
    precision_score,
    recall_score,
    roc_auc_score,
)
from sklearn.model_selection import RepeatedStratifiedKFold
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

FORBIDDEN = {"cad", "lad", "lcx", "rca", "cath"}
TARGETS = {"cad_present": "cad", "lad": "lad", "lcx": "lcx", "rca": "rca"}
CALIBRATION_BIN_COUNT = 5
_LOGIT_EPSILON = 1e-6
ID_NAMES = {"id", "patientid", "recordid", "subjectid", "serialnumber", "name"}
POSITIVE = {"1", "1.0", "true", "yes", "y", "positive", "pos", "present", "stenosis", "stenotic", "disease", "cad"}
NEGATIVE = {"0", "0.0", "false", "no", "n", "negative", "neg", "absent", "normal", "nocad", "nostenosis"}

# Source column (normalized) -> stable API/model feature key. All are available
# in the official 59-column UCI extension used for this prototype.
DEFAULT_FEATURE_MAP = {
    "age": "age",
    "sex": "sex",
    "bmi": "bmi",
    "dm": "diabetes",
    "htn": "hypertension",
    "currentsmoker": "smoking",
    "exsmoker": "ex_smoker",
    "fh": "family_history",
    "bp": "systolic_bp",
    "pr": "pulse_rate",
    "typicalchestpain": "typical_chest_pain",
    "stelevation": "st_elevation",
    "stdepression": "st_depression",
    "tinversion": "t_inversion",
    "lvh": "lvh",
    "fbs": "fbs",
    "tg": "tg",
    "ldl": "ldl",
    "hdl": "hdl",
    "eftte": "ef_tte",
    "regionrwma": "region_rwma",
    "vhd": "vhd",
}


def norm(name: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(name).strip().lower())


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_table(path: Path, sheet: str | None = None) -> pd.DataFrame:
    suffix = path.suffix.lower()
    if suffix in {".xlsx", ".xls"}:
        frame = pd.read_excel(path, sheet_name=sheet or 0)
    elif suffix == ".csv":
        frame = pd.read_csv(path)
    else:
        raise ValueError("Input must be .xlsx, .xls, or .csv")
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        raise ValueError("The selected dataset sheet is empty or could not be read")
    frame.columns = [str(column).strip() for column in frame.columns]
    if len({norm(column) for column in frame.columns}) != len(frame.columns):
        raise ValueError("Column names collide after normalization; resolve them in the source file")
    return frame


def find_targets(frame: pd.DataFrame) -> dict[str, str]:
    indexed = {norm(column): column for column in frame.columns}
    # The official UCI xlsx calls the overall angiography label "Cath" (CAD/Normal).
    # Some Track A/Kaggle variants expose a separate "CAD" column; prefer that.
    overall = indexed.get("cad") or indexed.get("cath")
    if overall is None:
        raise ValueError(f"Missing overall CAD label column ('CAD' or 'Cath'). Found: {list(frame.columns)}")
    result = {"cad_present": overall}
    for target in ["lad", "lcx", "rca"]:
        if target not in indexed:
            raise ValueError(f"Missing vessel label column '{target.upper()}'. Found: {list(frame.columns)}")
        result[target] = indexed[target]
    if norm(overall) == "cath":
        print("INFO: using Cath as the overall CAD target because the source file has no separate CAD column; Cath remains forbidden as a predictor.")
    return result


def parse_binary_label(value: Any, column: str) -> int | None:
    if pd.isna(value):
        return None
    if isinstance(value, (bool, np.bool_)):
        return int(value)
    text = str(value).strip().lower()
    token = re.sub(r"[^a-z0-9.]+", "", text)
    if token in POSITIVE:
        return 1
    if token in NEGATIVE:
        return 0
    try:
        number = float(text)
        if number in (0.0, 1.0):
            return int(number)
    except ValueError:
        pass
    raise ValueError(f"Unrecognized label {value!r} in {column!r}. Map its positive/negative values explicitly.")


def select_features(frame: pd.DataFrame, target_columns: dict[str, str]) -> list[str]:
    """Select the curated subset that is represented by the UI; return source names."""
    indexed = {norm(column): column for column in frame.columns}
    selected = [indexed[source] for source in DEFAULT_FEATURE_MAP if source in indexed]
    if not selected:
        raise ValueError("No recognized clinical predictors remain after the target/diagnostic leakage firewall")
    forbidden = [column for column in selected if norm(column) in FORBIDDEN]
    if forbidden or set(selected).intersection(target_columns.values()):
        raise RuntimeError(f"Leakage firewall failed: {forbidden}")
    missing = [source for source in DEFAULT_FEATURE_MAP if source not in indexed]
    if missing:
        print("WARNING: source file is missing optional curated fields: " + ", ".join(missing))
    return selected


def normalize_feature_types(frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    for column in output.columns:
        series = output[column]
        if pd.api.types.is_bool_dtype(series):
            output[column] = series.astype("object")
            continue
        if pd.api.types.is_numeric_dtype(series):
            continue
        stripped = series.astype("string").str.strip().replace({"": pd.NA, "?": pd.NA, "NA": pd.NA, "nan": pd.NA})
        if norm(column) == "sex":
            # The source xlsx contains the spelling "Fmale"; normalize without changing target labels.
            stripped = stripped.map(lambda value: "Female" if str(value).strip().lower() in {"fmale", "female", "f"} else ("Male" if str(value).strip().lower() in {"male", "m"} else value))
        numeric = pd.to_numeric(stripped, errors="coerce")
        nonmissing = stripped.notna().sum()
        if nonmissing and numeric.notna().sum() / nonmissing >= 0.95:
            output[column] = numeric
        else:
            output[column] = stripped.astype("object")
    return output


def make_pipeline(x: pd.DataFrame) -> Pipeline:
    categorical = []
    numeric = []
    for column in x.columns:
        series = x[column]
        is_cat = (not pd.api.types.is_numeric_dtype(series)) or pd.api.types.is_bool_dtype(series)
        if not is_cat and series.nunique(dropna=True) <= 10:
            is_cat = True
        (categorical if is_cat else numeric).append(column)

    transformers = []
    if numeric:
        numeric_pipe = Pipeline([
            ("impute", SimpleImputer(strategy="median", add_indicator=True, keep_empty_features=True)),
            ("scale", StandardScaler()),
        ])
        transformers.append(("num", numeric_pipe, numeric))
    if categorical:
        categorical_pipe = Pipeline([
            ("impute", SimpleImputer(strategy="most_frequent", keep_empty_features=True)),
            ("onehot", OneHotEncoder(handle_unknown="ignore", sparse_output=False)),
        ])
        transformers.append(("cat", categorical_pipe, categorical))
    prep = ColumnTransformer(transformers, remainder="drop", verbose_feature_names_out=True)
    classifier = LogisticRegression(
        C=0.5,
        solver="liblinear",
        class_weight="balanced",
        max_iter=3000,
        random_state=2026,
    )
    return Pipeline([("prep", prep), ("clf", classifier)])


def _safe_metrics(y_true: np.ndarray, probability: np.ndarray, threshold: float = 0.5) -> dict[str, float]:
    predicted = (probability >= threshold).astype(int)
    metrics = {
        "accuracy": accuracy_score(y_true, predicted),
        "precision": precision_score(y_true, predicted, zero_division=0),
        "recall_sensitivity": recall_score(y_true, predicted, zero_division=0),
        "specificity": recall_score(y_true, predicted, pos_label=0, zero_division=0),
        "f1": f1_score(y_true, predicted, zero_division=0),
        "brier": brier_score_loss(y_true, probability),
    }
    metrics["roc_auc"] = roc_auc_score(y_true, probability) if len(np.unique(y_true)) == 2 else float("nan")
    metrics["pr_auc"] = average_precision_score(y_true, probability) if len(np.unique(y_true)) == 2 else float("nan")
    return {key: float(value) for key, value in metrics.items()}


def calibration_summary(
    y_true: np.ndarray,
    probability: np.ndarray,
    n_bins: int = CALIBRATION_BIN_COUNT,
) -> dict[str, Any]:
    """Summarize uncalibrated out-of-fold scores with quantile bins.

    The bins are formed from held-out scores only. ``slope`` and ``intercept``
    come from a descriptive, unpenalized logistic recalibration fit,
    ``logit(observed) ~= intercept + slope * logit(score)``; fitting that
    diagnostic does not recalibrate the model or its reported scores.
    """
    labels = np.asarray(y_true)
    scores = np.asarray(probability, dtype=float)
    if labels.ndim != 1 or scores.ndim != 1 or len(labels) != len(scores) or len(labels) == 0:
        raise ValueError("Calibration labels and scores must be non-empty arrays of equal length")
    if not np.isin(labels, [0, 1]).all():
        raise ValueError("Calibration labels must be binary 0/1 values")
    labels = labels.astype(int)
    if set(np.unique(labels)) != {0, 1}:
        raise ValueError("Calibration needs both positive and negative cases")
    if not np.isfinite(scores).all() or np.any((scores < 0.0) | (scores > 1.0)):
        raise ValueError("Calibration scores must be finite probabilities in [0, 1]")
    if isinstance(n_bins, (bool, np.bool_)) or not isinstance(n_bins, (int, np.integer)):
        raise ValueError("Calibration bin count must be a positive integer")
    n_bins = int(n_bins)
    if n_bins < 1 or n_bins > len(labels):
        raise ValueError("Calibration bin count must be between 1 and the number of predictions")

    # Rank-based quantile bins keep every bin non-empty and make the counts
    # differ by at most one, including when many held-out scores are tied.
    order = np.argsort(scores, kind="stable")
    bins = []
    for bin_index, indices in enumerate(np.array_split(order, n_bins)):
        bins.append({
            "bin": bin_index,
            "count": int(len(indices)),
            "mean_predicted_score": float(np.mean(scores[indices])),
            "observed_fraction": float(np.mean(labels[indices])),
        })

    clipped = np.clip(scores, _LOGIT_EPSILON, 1.0 - _LOGIT_EPSILON)
    logits = np.log(clipped / (1.0 - clipped))
    recalibration = LogisticRegression(penalty=None, solver="newton-cg", max_iter=1000, tol=1e-8)
    recalibration.fit(logits.reshape(-1, 1), labels)
    slope = float(recalibration.coef_[0][0])
    intercept = float(recalibration.intercept_[0])
    if not np.isfinite([slope, intercept]).all():
        raise ValueError("Calibration slope and intercept must be finite")

    return {
        "status": "uncalibrated_research",
        "method": "pooled_out_of_fold_quantile_bins_and_logistic_recalibration",
        "binning": "quantile",
        "n_bins": n_bins,
        "sample_count": int(len(labels)),
        "prediction_count": int(len(labels)),
        "bins": bins,
        "slope": slope,
        "intercept": intercept,
        "note": (
            "Descriptive internal-CV calibration diagnostic for uncalibrated scores; "
            "it is not post-hoc calibration, external validation, or a clinical benchmark."
        ),
    }


def subgroup_summary(
    frame: pd.DataFrame,
    y_true: np.ndarray,
    probability: np.ndarray,
    minimum_n: int = 30,
) -> dict[str, Any]:
    """Describe held-out performance by source Sex and predefined age bands.

    Grouping variables are used only for reporting, never added to model inputs
    by this helper. ``n`` is the number of unique rows represented in the input.
    Metrics are withheld when a stratum contains only one outcome class.
    """
    labels = np.asarray(y_true)
    scores = np.asarray(probability, dtype=float)
    if labels.ndim != 1 or scores.ndim != 1 or len(labels) != len(scores) or len(labels) != len(frame) or len(labels) == 0:
        raise ValueError("Subgroup data, labels, and scores must have matching non-empty rows")
    if not np.isin(labels, [0, 1]).all():
        raise ValueError("Subgroup labels must be binary 0/1 values")
    if not np.isfinite(scores).all() or np.any((scores < 0) | (scores > 1)):
        raise ValueError("Subgroup scores must be finite probabilities in [0, 1]")
    if isinstance(minimum_n, (bool, np.bool_)) or not isinstance(minimum_n, (int, np.integer)) or minimum_n < 1:
        raise ValueError("minimum_n must be a positive integer")

    indexed = {norm(column): column for column in frame.columns}
    groups: dict[str, pd.Series] = {}
    if "sex" in indexed:
        groups["sex"] = frame[indexed["sex"]].astype("string").str.strip().str.lower().replace({"fmale": "female", "f": "female", "m": "male"}).fillna("unknown")
    if "age" in indexed:
        age = pd.to_numeric(frame[indexed["age"]], errors="coerce")
        groups["age_band"] = pd.Series(np.select([age < 50, (age >= 50) & (age <= 65), age > 65], ["<50", "50-65", ">65"], default="unknown"), index=frame.index)

    output: dict[str, Any] = {"minimum_n": int(minimum_n), "note": "Descriptive internal-CV subgroup diagnostics; not a fairness or clinical validation claim."}
    for dimension, values in groups.items():
        strata = []
        for label in sorted(values.unique().tolist()):
            mask = values.to_numpy() == label
            subgroup_y, subgroup_score = labels[mask], scores[mask]
            count = int(mask.sum())
            metrics = _safe_metrics(subgroup_y, subgroup_score) if len(np.unique(subgroup_y)) == 2 else None
            if metrics is not None:
                metrics = {key: (value if np.isfinite(value) else None) for key, value in metrics.items()}
            strata.append({
                "group": str(label), "n": count,
                "positive": int(subgroup_y.sum()), "negative": int(count - subgroup_y.sum()),
                "underpowered": count < minimum_n,
                "metrics": metrics,
            })
        output[dimension] = strata
    return output


def repeated_cv(x: pd.DataFrame, y: np.ndarray) -> dict[str, Any]:
    counts = np.bincount(y.astype(int), minlength=2)
    minority = int(counts.min())
    if minority < 2:
        raise ValueError("Each target needs at least two positive and two negative cases for stratified CV")
    folds = min(5, minority)
    splitter = RepeatedStratifiedKFold(n_splits=folds, n_repeats=5, random_state=2026)
    template = make_pipeline(x)
    rows = []
    held_out_labels = []
    held_out_probabilities = []
    probability_totals = np.zeros(len(y), dtype=float)
    prediction_counts = np.zeros(len(y), dtype=int)
    for train_index, test_index in splitter.split(x, y):
        model = clone(template)
        model.fit(x.iloc[train_index], y[train_index])
        probability = model.predict_proba(x.iloc[test_index])[:, 1]
        rows.append(_safe_metrics(y[test_index], probability))
        held_out_labels.append(y[test_index].astype(int))
        held_out_probabilities.append(probability)
        probability_totals[test_index] += probability
        prediction_counts[test_index] += 1
    summary = {}
    for key in rows[0]:
        values = np.array([row[key] for row in rows], dtype=float)
        summary[key] = {"mean": float(np.nanmean(values)), "sd_across_folds": float(np.nanstd(values, ddof=1))}
    calibration = calibration_summary(
        np.concatenate(held_out_labels),
        np.concatenate(held_out_probabilities),
    )
    # The pooled calibration arrays contain one held-out prediction per sample
    # per repeat. Make that explicit so 5 repeats are not read as 5x as many
    # independent patients.
    calibration["sample_count"] = int(len(y))
    calibration["prediction_count"] = int(sum(bin_row["count"] for bin_row in calibration["bins"]))
    calibration["note"] = (
        "Pooled held-out predictions from all repeats; repeats reuse the same samples and are not "
        "independent patients. Descriptive diagnostic for uncalibrated scores only—not post-hoc "
        "calibration, external validation, or a clinical benchmark."
    )
    return {
        "folds": folds,
        "repeats": 5,
        "fold_metrics": rows,
        "summary": summary,
        "calibration": calibration,
        "subgroups": subgroup_summary(x, y, probability_totals / prediction_counts),
        "class_counts": {"negative": int(counts[0]), "positive": int(counts[1])},
        "threshold": 0.5,
        "note": "Repeated internal CV of a fixed baseline; not external validation and not a clinical benchmark.",
    }


def label_consistency(frame: pd.DataFrame, target_columns: dict[str, str]) -> dict[str, Any] | None:
    """Compare overall CAD label with the OR of the three vessel labels where all exist."""
    parsed = {}
    for key, column in target_columns.items():
        parsed[key] = [parse_binary_label(value, column) for value in frame[column].tolist()]
    valid = []
    for idx in range(len(frame)):
        values = [parsed[key][idx] for key in ["cad_present", "lad", "lcx", "rca"]]
        if all(value is not None for value in values):
            overall, lad, lcx, rca = values
            valid.append(overall == int(bool(lad or lcx or rca)))
    if not valid:
        return None
    return {"rows_compared": len(valid), "agreement_rate": float(np.mean(valid)), "disagreements": int(len(valid) - sum(valid)), "note": "QA comparison only; source target is retained as supplied."}


def train(data_path: Path, output_dir: Path, sheet: str | None = None) -> None:
    frame = read_table(data_path, sheet)
    target_columns = find_targets(frame)
    feature_sources = select_features(frame, target_columns)
    source_to_canonical = {source: DEFAULT_FEATURE_MAP[norm(source)] for source in feature_sources}
    x_raw = frame[feature_sources].rename(columns=source_to_canonical)
    x_all = normalize_feature_types(x_raw)
    feature_columns = list(x_all.columns)
    if any(norm(name) in FORBIDDEN for name in feature_columns):
        raise RuntimeError("Forbidden target/diagnostic field found in canonical model features")

    models: dict[str, Any] = {}
    metrics: dict[str, Any] = {}
    row_counts: dict[str, int] = {}
    for target, column in target_columns.items():
        parsed = [parse_binary_label(value, column) for value in frame[column].tolist()]
        keep = np.array([value is not None for value in parsed])
        y = np.array([value for value in parsed if value is not None], dtype=int)
        x = x_all.loc[keep].reset_index(drop=True)
        if len(np.unique(y)) != 2:
            raise ValueError(f"Target {column!r} must contain both positive and negative cases")
        metrics[target] = repeated_cv(x, y)
        model = make_pipeline(x)
        model.fit(x, y)
        models[target] = model
        row_counts[target] = int(len(y))
        print(f"{target} (label={column}): n={len(y)}; positive={int(y.sum())}; CV ROC-AUC={metrics[target]['summary']['roc_auc']['mean']:.3f}")

    output_dir.mkdir(parents=True, exist_ok=True)
    consistency = label_consistency(frame, target_columns)
    metadata = {
        "model_id": "z-alizadeh-logistic-baseline",
        "version": "research-1.1.0",
        "dataset_name": "UCI extension of Z-Alizadeh Sani",
        "dataset_filename": data_path.name,
        "dataset_sha256": file_sha256(data_path),
        "source_rows": int(len(frame)),
        "feature_count": len(feature_columns),
        "feature_mapping": source_to_canonical,
        "target_columns": target_columns,
        "row_counts_by_target": row_counts,
        "label_consistency": consistency,
        "calibration_status": "uncalibrated_research",
        "training_library": f"scikit-learn {sklearn.__version__}",
        "leakage_exclusions": sorted(FORBIDDEN),
        "intended_use": "Research-only model for source-dataset prevalent CAD/vessel labels; no clinical use.",
    }
    bundle = {"models": models, "feature_columns": feature_columns, "metadata": metadata}
    joblib.dump(bundle, output_dir / "model_bundle.joblib", compress=3)
    (output_dir / "metrics.json").write_text(json.dumps(metrics, indent=2, allow_nan=False), encoding="utf-8")
    (output_dir / "feature_manifest.json").write_text(json.dumps({
        "feature_columns": feature_columns,
        "source_to_canonical": source_to_canonical,
        "target_columns": target_columns,
        "forbidden_predictors": sorted(FORBIDDEN),
        "dataset_sha256": metadata["dataset_sha256"],
        "label_consistency": consistency,
    }, indent=2), encoding="utf-8")
    print(f"Label consistency (CAD vs any target vessel): {consistency}")
    print(f"\nWrote research bundle to {output_dir / 'model_bundle.joblib'}")
    print("Do not use clinical scores until independent validation, calibration, regulatory, privacy and workflow gates are passed.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Train Track A CAD/vessel logistic-regression baselines")
    parser.add_argument("--data", required=True, type=Path, help="Path to the UCI extension .xlsx or .csv")
    parser.add_argument("--out", type=Path, default=Path("artifacts"), help="Output directory (default: artifacts)")
    parser.add_argument("--sheet", default=None, help="Optional Excel worksheet name")
    args = parser.parse_args()
    if not args.data.is_file():
        raise SystemExit(f"Dataset not found: {args.data}")
    train(args.data, args.out, args.sheet)


if __name__ == "__main__":
    main()
