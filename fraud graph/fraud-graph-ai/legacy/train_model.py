# %% [markdown]
# # Fraud Detection: Model Training (v2)
# Dataset: Kaggle "Credit Card Fraud Detection" -> put creditcard.csv next to this file.
# Works as a normal script (python train_model.py) or cell-by-cell in VS Code / Jupyter / Colab.
#
# What's new in v2:
# - XGBoost added (optional: pip install xgboost)
# - Train / validation / test split. Model and threshold are chosen on the VALIDATION set,
#   and the TEST set is only used for the final report (no peeking).
# - Best decision threshold found automatically and saved for the app
# - All output also saved to metrics.txt

# %%
import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    average_precision_score,
    classification_report,
    confusion_matrix,
    precision_recall_curve,
)
from sklearn.model_selection import train_test_split
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

lines = []


def log(*args):
    """Print and remember everything so it can be saved to metrics.txt."""
    text = " ".join(str(a) for a in args)
    print(text)
    lines.append(text)


# %% [markdown]
# ## 1. Load and look at the data

# %%
df = pd.read_csv("creditcard.csv")
log("Shape:", df.shape)
log(df["Class"].value_counts().to_string())
log(f"Fraud rate: {df['Class'].mean():.4%}")

# %% [markdown]
# ## 2. Split into train (60%) / validation (20%) / test (20%)
# stratify keeps the fraud ratio the same in every part.

# %%
X = df.drop(columns=["Class"])
y = df["Class"]
X_temp, X_test, y_temp, y_test = train_test_split(
    X, y, test_size=0.2, stratify=y, random_state=42
)
X_train, X_val, y_train, y_val = train_test_split(
    X_temp, y_temp, test_size=0.25, stratify=y_temp, random_state=42
)
log(f"Train: {len(X_train)}  Validation: {len(X_val)}  Test: {len(X_test)}")

# %% [markdown]
# ## 3. Define the models
# Class weights tell the model that missing a fraud is much worse than a false alarm.

# %%
models = {
    "Logistic Regression": make_pipeline(
        StandardScaler(),
        LogisticRegression(class_weight="balanced", max_iter=1000),
    ),
    "Random Forest": RandomForestClassifier(
        n_estimators=100, max_depth=12, class_weight="balanced",
        n_jobs=-1, random_state=42,
    ),
}

try:
    from xgboost import XGBClassifier

    models["XGBoost"] = XGBClassifier(
        n_estimators=300, max_depth=4, learning_rate=0.1,
        scale_pos_weight=(y_train == 0).sum() / (y_train == 1).sum(),
        eval_metric="aucpr", n_jobs=-1, random_state=42,
    )
except ImportError:
    log("\n(xgboost not installed, skipping it. Install with: pip install xgboost)")

# %% [markdown]
# ## 4. Train every model and compare them on the VALIDATION set

# %%
val_scores = {}
for name, model in models.items():
    model.fit(X_train, y_train)
    val_probs = model.predict_proba(X_val)[:, 1]
    val_scores[name] = average_precision_score(y_val, val_probs)
    log(f"{name}: validation PR-AUC = {val_scores[name]:.4f}")

best_name = max(val_scores, key=val_scores.get)
best_model = models[best_name]
log(f"\nBest model on validation: {best_name}")

# %% [markdown]
# ## 5. Find the best decision threshold (on validation data)
# The default 0.5 is rarely the best cut-off for fraud. We pick the one with the best F1
# (a balance of precision and recall), rounded to 0.05 so it fits the app's slider.

# %%
val_probs = best_model.predict_proba(X_val)[:, 1]
precision, recall, thresholds = precision_recall_curve(y_val, val_probs)
f1 = 2 * precision[:-1] * recall[:-1] / (precision[:-1] + recall[:-1] + 1e-12)
best_threshold = float(thresholds[np.argmax(f1)])
best_threshold = float(np.clip(round(round(best_threshold / 0.05) * 0.05, 2), 0.05, 0.95))
log(f"Chosen threshold: {best_threshold}")

# %% [markdown]
# ## 6. Final report on the untouched TEST set

# %%
test_probs = best_model.predict_proba(X_test)[:, 1]
log(f"\n===== FINAL RESULTS: {best_name} on test set =====")
log(f"Test PR-AUC: {average_precision_score(y_test, test_probs):.4f}")

for t in sorted({0.5, best_threshold}):
    preds = (test_probs >= t).astype(int)
    log(f"\n--- Threshold {t} ---")
    log(classification_report(y_test, preds, digits=4))
    log("Confusion matrix [[TN, FP], [FN, TP]]:")
    log(confusion_matrix(y_test, preds))

log("\nPrecision/recall at different thresholds (test set), great for a slide:")
log(f"{'threshold':>9} {'frauds caught':>14} {'false alarms':>13} {'precision':>10} {'recall':>7}")
n_fraud = int(y_test.sum())
for t in [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9]:
    preds = (test_probs >= t).astype(int)
    tp = int(((preds == 1) & (y_test == 1)).sum())
    fp = int(((preds == 1) & (y_test == 0)).sum())
    prec = tp / (tp + fp) if (tp + fp) else 0.0
    log(f"{t:>9} {f'{tp}/{n_fraud}':>14} {fp:>13} {prec:>10.3f} {tp / n_fraud:>7.3f}")

# %% [markdown]
# ## 7. Save everything for the app

# %%
joblib.dump(
    {
        "model": best_model,
        "features": list(X.columns),
        "threshold": best_threshold,
        "model_name": best_name,
    },
    "model.pkl",
)

test_df = X_test.assign(Class=y_test)
frauds = test_df[test_df["Class"] == 1]
legit = test_df[test_df["Class"] == 0]
sample = pd.concat([
    frauds.sample(min(20, len(frauds)), random_state=42),
    legit.sample(80, random_state=42),
]).sample(frac=1, random_state=42).reset_index(drop=True)
sample.to_csv("sample_transactions.csv", index=False)

with open("metrics.txt", "w", encoding="utf-8") as f:
    f.write("\n".join(lines))

log("\nSaved model.pkl, sample_transactions.csv and metrics.txt -> now run: streamlit run app.py")
