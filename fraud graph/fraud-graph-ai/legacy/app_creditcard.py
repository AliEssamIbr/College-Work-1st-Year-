import os

import joblib
import numpy as np
import pandas as pd
import streamlit as st

st.set_page_config(page_title="Fraud Detection", page_icon="🛡️")
st.title("🛡️ Fraud Detection System")

MODEL_READY = os.path.exists("model.pkl") and os.path.exists("sample_transactions.csv")

if MODEL_READY:
    bundle = joblib.load("model.pkl")
    model, features = bundle["model"], bundle["features"]
    samples = pd.read_csv("sample_transactions.csv")
else:
    # Demo mode so the app can be built before the real model exists.
    st.warning("Demo mode: model.pkl not found, so scores are fake. Run train_model.py first.")
    rng = np.random.default_rng(0)
    cols = ["Time"] + [f"V{i}" for i in range(1, 29)] + ["Amount"]
    samples = pd.DataFrame(rng.normal(size=(50, len(cols))), columns=cols)
    samples["Time"] = rng.integers(0, 172000, 50)
    samples["Amount"] = rng.uniform(1, 500, 50).round(2)
    samples["Class"] = (rng.random(50) < 0.2).astype(int)


def score(df: pd.DataFrame) -> np.ndarray:
    """Return fraud probability for each row. This is the one function that talks to the model."""
    if MODEL_READY:
        return model.predict_proba(df[features])[:, 1]
    return np.array([np.random.default_rng(int(i)).random() for i in df.index])


samples["fraud_probability"] = score(samples)

default_threshold = float(bundle.get("threshold", 0.5)) if MODEL_READY else 0.5
threshold = st.sidebar.slider("Fraud threshold", 0.05, 0.95, default_threshold, 0.05)
st.sidebar.caption(
    "Lower = catches more fraud but blocks more real customers. "
    f"Default ({default_threshold}) is the best balance found during training."
)

st.subheader("Check a transaction")
idx = st.selectbox("Pick a transaction", samples.index)
row = samples.loc[idx]

c1, c2 = st.columns(2)
c1.metric("Amount", f"{row['Amount']:,.2f}")
c2.metric("Fraud probability", f"{row['fraud_probability']:.1%}")

if row["fraud_probability"] >= threshold:
    st.error("⚠️ Flagged as suspicious")
else:
    st.success("✅ Looks legitimate")

with st.expander("Show actual label (demo only)"):
    st.write("Fraud" if row["Class"] == 1 else "Legitimate")

st.subheader("All flagged transactions")
flagged = samples[samples["fraud_probability"] >= threshold].sort_values(
    "fraud_probability", ascending=False
)
st.caption(f"{len(flagged)} of {len(samples)} transactions flagged")
st.dataframe(flagged[["Time", "Amount", "fraud_probability", "Class"]])
