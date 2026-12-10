import json
import os

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from graph_utils import (
    build_graphs, describe_ring, explain_account, find_rings, load_data,
    match_truth, neighborhood_layout,
)

st.set_page_config(page_title="Fraud Ring Detection", page_icon="🕸️", layout="wide")
st.title("🕸️ Fraud Ring Detection")
st.caption("AI that flags suspicious accounts, then reveals how they are connected.")

dataset = st.sidebar.radio("Dataset", ["Synthetic demo", "IBM benchmark"])
if dataset == "IBM benchmark":
    import ibm_view
    ibm_view.render(st, go)
    st.stop()

DATA_DIR, RES_DIR = "data", "results"
REQUIRED = [
    f"{DATA_DIR}/accounts.csv", f"{DATA_DIR}/devices.csv", f"{DATA_DIR}/transactions.csv",
    f"{RES_DIR}/accounts_scored.csv", f"{RES_DIR}/features.csv", f"{RES_DIR}/config.json",
]
if not all(os.path.exists(p) for p in REQUIRED):
    st.error("Data not found. Run these two commands first, then refresh:")
    st.code("python generate_data.py\npython detect_rings.py")
    st.stop()


@st.cache_data
def load_all():
    accounts, devices, tx = load_data(DATA_DIR)
    scored = pd.read_csv(f"{RES_DIR}/accounts_scored.csv")
    feats = pd.read_csv(f"{RES_DIR}/features.csv", index_col=0)
    with open(f"{RES_DIR}/config.json") as f:
        cfg = json.load(f)
    return accounts, devices, tx, scored, feats, cfg


@st.cache_resource
def get_graphs():
    accounts, devices, tx, *_ = load_all()
    return build_graphs(accounts, devices, tx)


accounts, devices, tx, scored, feats, cfg = load_all()
G_tx, G_dev, G_all = get_graphs()
scores = scored.set_index("account_id")["fraud_probability"]
age = accounts.set_index("account_id")["account_age_days"]

# ---------------------------------------------------------------- sidebar
st.sidebar.header("Settings")
threshold = st.sidebar.slider("Fraud threshold", 0.05, 0.95, float(cfg["threshold"]), 0.05)
st.sidebar.caption(
    "Accounts scoring above this are flagged. Lower = catches more fraud but flags more innocent "
    f"accounts. Default ({cfg['threshold']}) is the best balance found in training."
)
min_size = st.sidebar.slider("Minimum ring size", 2, 10, int(cfg.get("min_ring_size", 3)))
show_truth = st.sidebar.checkbox("Show ground truth (demo only)", value=False)

flagged = scores[scores >= threshold].index.tolist()
rings = find_rings(G_all, flagged, min_size)

c1, c2, c3 = st.columns(3)
c1.metric("Accounts", f"{len(scores):,}")
c2.metric("Flagged accounts", f"{len(flagged):,}")
c3.metric("Suspected rings", len(rings))


# ---------------------------------------------------------------- drawing
def draw(members, title):
    lay = neighborhood_layout(G_all, members)
    pos = {n["id"]: (n["x"], n["y"]) for n in lay["nodes"]}

    def edge_trace(kind, name, color, dash):
        xs, ys = [], []
        for e in lay["edges"]:
            if e[kind]:
                xs += [pos[e["u"]][0], pos[e["v"]][0], None]
                ys += [pos[e["u"]][1], pos[e["v"]][1], None]
        return go.Scatter(x=xs, y=ys, mode="lines", name=name, hoverinfo="skip",
                          line=dict(width=1.2, color=color, dash=dash))

    def node_trace(is_member, name, color, size):
        nodes = [n for n in lay["nodes"] if n["is_member"] == is_member]
        return go.Scatter(
            x=[n["x"] for n in nodes], y=[n["y"] for n in nodes], mode="markers", name=name,
            marker=dict(size=size, color=color, line=dict(width=1, color="white")),
            text=[f"Account {n['id']}<br>fraud score {scores[n['id']]:.0%}"
                  f"<br>account age {age[n['id']]} days" for n in nodes],
            hoverinfo="text",
        )

    fig = go.Figure(data=[
        edge_trace("transfer", "Money transfer", "#9aa0a6", "solid"),
        edge_trace("device", "Shared device", "#f59e0b", "dash"),
        node_trace(False, "Connected account", "#9aa0a6", 9),
        node_trace(True, "Flagged account", "#dc2626", 14),
    ])
    fig.update_layout(
        title=title, height=560, margin=dict(l=0, r=0, t=40, b=0),
        xaxis=dict(visible=False), yaxis=dict(visible=False),
        legend=dict(orientation="h", y=-0.05),
    )
    return fig


tab_rings, tab_account = st.tabs(["Suspected rings", "Check an account"])

# ---------------------------------------------------------------- tab 1
with tab_rings:
    if not rings:
        st.info("No rings at this threshold. Try lowering it in the sidebar.")
    else:
        rows = []
        for i, members in enumerate(rings, start=1):
            d = describe_ring(members, G_tx, devices, scores)
            row = {
                "Ring": f"R{i}",
                "Accounts": d["size"],
                "Avg fraud score": round(d["avg_score"], 2),
                "Shared devices": d["shared_devices"],
                "Transfers inside": d["internal_transfers"],
                "Money inside": d["internal_amount"],
                "Biggest money loop": d["largest_money_loop"],
            }
            if show_truth:
                real, purity = match_truth(members, accounts)
                row["Real ring"] = f"#{real} ({purity:.0%} match)" if real >= 0 else "not a ring"
            rows.append(row)
        st.dataframe(pd.DataFrame(rows), hide_index=True)

        choice = st.selectbox("Look at a ring", [r["Ring"] for r in rows])
        members = rings[int(choice[1:]) - 1]
        st.plotly_chart(draw(members, f"{choice}: {len(members)} linked accounts"))
        st.caption("Red = flagged accounts in this ring. Grey = other accounts they trade with. "
                   "Orange dashed lines = accounts that used the same device.")

# ---------------------------------------------------------------- tab 2
with tab_account:
    default_id = int(scores.idxmax())
    acct = st.number_input("Account ID", min_value=int(scores.index.min()),
                           max_value=int(scores.index.max()), value=default_id, step=1)
    if acct not in scores.index:
        st.warning("No account with that ID.")
    else:
        p = float(scores[acct])
        a1, a2 = st.columns(2)
        a1.metric("Fraud probability", f"{p:.1%}")
        a2.metric("Account age", f"{int(age[acct])} days")
        if p >= threshold:
            st.error("⚠️ Flagged as suspicious")
        else:
            st.success("✅ Looks legitimate")
        st.markdown("**Signals**")
        for reason in explain_account(feats.loc[acct]):
            st.markdown(f"- {reason}")
        if show_truth:
            st.caption("Ground truth: " + ("fraud ring member" if
                       int(accounts.set_index("account_id").loc[acct, "is_fraud"]) else "normal account"))
        st.plotly_chart(draw([int(acct)], f"Account {int(acct)} and its connections"))
