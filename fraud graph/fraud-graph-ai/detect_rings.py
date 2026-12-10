"""
Fraud ring detection.

Pipeline
  1. Load accounts / devices / transfers and build the graph.
  2. Compute features for every account (behaviour-only AND graph-based).
  3. Score every account with a model. Scores are "out-of-fold": whole rings are held out
     of training in each fold, so the model is always judged on rings it has never seen.
  4. Flag accounts above a threshold, then group flagged accounts that are connected to
     each other. Each group is a suspected fraud ring.
  5. Compare with the planted rings and save everything for the app.

Run:  python detect_rings.py        (after python generate_data.py)
"""
import argparse
import json
import os

import joblib
import numpy as np
import pandas as pd
from sklearn.base import clone
from sklearn.ensemble import RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, precision_recall_curve
from sklearn.model_selection import StratifiedGroupKFold
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from graph_utils import (
    BASELINE_FEATURES, GRAPH_FEATURES, build_graphs, compute_features,
    describe_ring, evaluate_rings, find_rings, load_data,
)


def make_models():
    return {
        "Logistic Regression": make_pipeline(
            StandardScaler(), LogisticRegression(class_weight="balanced", max_iter=2000)),
        "Random Forest": RandomForestClassifier(
            n_estimators=300, min_samples_leaf=2, class_weight="balanced_subsample",
            n_jobs=-1, random_state=42),
    }


def out_of_fold(model, X, y, groups, n_splits=5, seed=42):
    """Score each account with a model that never saw its ring during training."""
    oof = np.zeros(len(y))
    cv = StratifiedGroupKFold(n_splits=n_splits, shuffle=True, random_state=seed)
    for train, test in cv.split(X, y, groups):
        m = clone(model)
        m.fit(X.iloc[train], y.iloc[train])
        oof[test] = m.predict_proba(X.iloc[test])[:, 1]
    return oof


def best_f1_threshold(y, p):
    prec, rec, thr = precision_recall_curve(y, p)
    f1 = 2 * prec[:-1] * rec[:-1] / (prec[:-1] + rec[:-1] + 1e-12)
    t = float(thr[int(np.argmax(f1))])
    return float(np.clip(round(round(t / 0.05) * 0.05, 2), 0.05, 0.95))


def prf(y, p, t):
    pred = p >= t
    tp = int((pred & (y == 1)).sum())
    fp = int((pred & (y == 0)).sum())
    fn = int((~pred & (y == 1)).sum())
    prec = tp / (tp + fp) if tp + fp else 0.0
    rec = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
    return prec, rec, f1, tp, fp, fn


def main(data_dir="data", out_dir="results", min_ring_size=3):
    os.makedirs(out_dir, exist_ok=True)
    lines = []

    def log(*args):
        text = " ".join(str(a) for a in args)
        print(text)
        lines.append(text)

    accounts, devices, tx = load_data(data_dir)
    log(f"Accounts: {len(accounts)}  Fraud accounts: {int(accounts['is_fraud'].sum())} "
        f"({accounts['is_fraud'].mean():.2%})  Real rings: {accounts[accounts.ring_id >= 0]['ring_id'].nunique()}")
    log(f"Transfers: {len(tx)}  Device links: {len(devices)}")

    log("\nBuilding graph and features (this can take a minute)...")
    G_tx, G_dev, G_all = build_graphs(accounts, devices, tx)
    feats = compute_features(accounts, devices, tx, G_tx, G_dev, G_all)

    y = pd.Series(accounts["is_fraud"].values, index=feats.index)
    # ring members are kept together in one fold, so test rings are always unseen rings
    groups = np.where(accounts["ring_id"].values >= 0, accounts["ring_id"].values,
                      1_000_000 + accounts["account_id"].values)

    # ---------------------------------------------------------------- compare models
    log("\n===== Does the graph help? (5-fold, unseen rings, PR-AUC) =====")
    runs = {}
    for set_name, cols in [("No graph", BASELINE_FEATURES), ("With graph", BASELINE_FEATURES + GRAPH_FEATURES)]:
        for model_name, model in make_models().items():
            oof = out_of_fold(model, feats[cols], y, groups)
            ap = average_precision_score(y, oof)
            runs[(set_name, model_name)] = (ap, oof, cols, model)
            log(f"{set_name:<11} {model_name:<20} PR-AUC = {ap:.3f}")

    # ---------------------------------------------------------------- pick best graph model
    best_key = max((k for k in runs if k[0] == "With graph"), key=lambda k: runs[k][0])
    best_ap, oof, cols, best_model = runs[best_key]
    base_key = max((k for k in runs if k[0] == "No graph"), key=lambda k: runs[k][0])
    threshold = best_f1_threshold(y.values, oof)

    log(f"\nBest model: {best_key[1]} with graph features (PR-AUC {best_ap:.3f}), threshold {threshold}")
    log("\n===== Account-level detection at each model's best threshold =====")
    log(f"{'model':<30} {'threshold':>9} {'caught':>9} {'false alarms':>13} {'precision':>10} {'recall':>7} {'F1':>6}")
    for label, key in [("No graph: " + base_key[1], base_key), ("With graph: " + best_key[1], best_key)]:
        p = runs[key][1]
        t = best_f1_threshold(y.values, p)
        prec, rec, f1, tp, fp, fn = prf(y.values, p, t)
        log(f"{label:<30} {t:>9} {f'{tp}/{tp + fn}':>9} {fp:>13} {prec:>10.3f} {rec:>7.3f} {f1:>6.3f}")

    # ---------------------------------------------------------------- rings
    scores = pd.Series(oof, index=feats.index)
    flagged = scores[scores >= threshold].index.tolist()
    rings = find_rings(G_all, flagged, min_ring_size)
    ev = evaluate_rings(rings, accounts)

    log("\n===== Ring detection =====")
    log(f"Flagged accounts: {len(flagged)}  ->  suspected rings: {len(rings)}")
    log(f"Real rings found (>=60% of members grouped together): {ev['rings_found']}/{ev['true_rings']}")
    log(f"Average share of each real ring's members recovered: {ev['avg_member_recall']:.1%}")
    log(f"Suspected rings that are real rings: {ev['groups_that_are_real_rings']}/{ev['predicted_groups']}")

    log("\nLargest suspected rings:")
    rows = []
    for i, members in enumerate(rings, start=1):
        d = describe_ring(members, G_tx, devices, scores)
        rows.append({"ring": f"R{i}", **d, "members": " ".join(map(str, members))})
    ring_df = pd.DataFrame(rows)
    if len(ring_df):
        log(ring_df.drop(columns="members").head(10).to_string(index=False))

    # ---------------------------------------------------------------- save for the app
    pred_ring = {a: f"R{i}" for i, members in enumerate(rings, start=1) for a in members}
    scored = pd.DataFrame({
        "account_id": feats.index,
        "fraud_probability": scores.values,
        "is_fraud": y.values,
        "ring_id": accounts["ring_id"].values,
    })
    scored["predicted_ring"] = scored["account_id"].map(pred_ring).fillna("")
    scored.to_csv(f"{out_dir}/accounts_scored.csv", index=False)
    feats.to_csv(f"{out_dir}/features.csv")
    ring_df.to_csv(f"{out_dir}/rings.csv", index=False)

    final = clone(best_model).fit(feats[cols], y)  # trained on everything, for scoring new accounts
    joblib.dump({"model": final, "features": cols, "threshold": threshold}, f"{out_dir}/model.pkl")
    with open(f"{out_dir}/config.json", "w") as f:
        json.dump({"threshold": threshold, "model_name": best_key[1], "min_ring_size": min_ring_size}, f)
    with open(f"{out_dir}/metrics.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    log(f"\nSaved results to {out_dir}/  ->  now run: streamlit run app.py")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default="data")
    parser.add_argument("--out-dir", default="results")
    parser.add_argument("--min-ring-size", type=int, default=3)
    args = parser.parse_args()
    main(args.data_dir, args.out_dir, args.min_ring_size)
