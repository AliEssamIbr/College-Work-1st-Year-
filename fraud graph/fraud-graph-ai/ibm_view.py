"""
Streamlit view for the IBM AML results.

Reads the small files written by ibm/ibm_pipeline.py (app_summary.json, app_rings.csv, app_nodes.csv,
app_edges.csv, app_accounts.csv), so the app never has to load millions of transactions.
app.py calls render(st, go) when the "IBM benchmark" dataset is chosen.
"""
import json
import os

import networkx as nx
import numpy as np
import pandas as pd

FILES = ["app_summary.json", "app_rings.csv", "app_nodes.csv", "app_edges.csv", "app_accounts.csv"]
RED, GREY, ORANGE, BLUE = "#dc2626", "#9aa0a6", "#f59e0b", "#2563eb"


# ------------------------------------------------------------------ files
def default_folder():
    for candidate in ["results_ibm", os.path.join("ibm", "results_ibm")]:
        if os.path.exists(os.path.join(candidate, "app_summary.json")):
            return candidate
    return os.path.join("ibm", "results_ibm")


def files_ready(folder):
    return all(os.path.exists(os.path.join(folder, f)) for f in FILES)


def load_files(folder):
    with open(os.path.join(folder, "app_summary.json"), encoding="utf-8") as fh:
        summary = json.load(fh)
    rings = pd.read_csv(os.path.join(folder, "app_rings.csv"), dtype={"matched_type": str}, keep_default_na=False)
    nodes = pd.read_csv(os.path.join(folder, "app_nodes.csv"), dtype={"account": str})
    edges = pd.read_csv(os.path.join(folder, "app_edges.csv"), dtype={"src": str, "dst": str})
    accounts = pd.read_csv(os.path.join(folder, "app_accounts.csv"), dtype={"account": str}, keep_default_na=False)
    for col in accounts.columns.difference(["account", "ring"]):
        accounts[col] = pd.to_numeric(accounts[col], errors="coerce").fillna(0)
    return summary, rings, nodes, edges, accounts


# ------------------------------------------------------------------ helpers
def pct(x, digits=1):
    return "n/a" if x is None or (isinstance(x, float) and np.isnan(x)) else f"{100 * x:.{digits}f}%"


def explain_account(row):
    """Plain-language signals from one row of app_accounts.csv. These describe the account, they are not the model's exact reasons."""
    reasons = []
    if row["n_forwarded"] >= 2 and row["forwarded_frac"] >= 0.3:
        reasons.append(f"Passed on {int(row['n_forwarded'])} of its {int(row['n_recv'])} incoming payments "
                       "within 3 days, for a similar amount")
    if row["loop_size"] >= 3:
        reasons.append(f"Sits in a closed loop of {int(row['loop_size'])} accounts where money circles back")
    if row["max_out_per_day"] >= 8:
        reasons.append(f"Sent money to {int(row['max_out_per_day'])} different accounts in a single day (fan-out)")
    if row["max_in_per_day"] >= 8:
        reasons.append(f"Received money from {int(row['max_in_per_day'])} different accounts in a single day (fan-in)")
    if row["nbr_flagged_count"] >= 2:
        reasons.append(f"{int(row['nbr_flagged_count'])} of the accounts it is linked to are also flagged")
    elif row["nbr_max_score"] >= 0.9:
        reasons.append(f"Linked to a highly suspicious account (score {row['nbr_max_score']:.0%})")
    if row["pass_through"] >= 0.9 and row["log_total_sent"] >= np.log1p(1000):
        reasons.append("Sends out almost as much money as it receives (money passes straight through)")
    return reasons or ["No single strong signal; the score comes from a mix of features"]


def ring_layout(nodes, edges, seed=7):
    g = nx.Graph()
    g.add_nodes_from(nodes["account"])
    g.add_edges_from(zip(edges["src"], edges["dst"]))
    return nx.spring_layout(g, seed=seed)


def draw_ring(go, nodes, edges, show_truth=False, highlight=None, title=""):
    """Network picture: flagged accounts in red, their closest neighbours in grey."""
    pos = ring_layout(nodes, edges)
    edges = edges[edges["src"].isin(pos.keys()) & edges["dst"].isin(pos.keys())]

    def line_trace(sub, name, color, width):
        xs, ys = [], []
        for s, d in zip(sub["src"], sub["dst"]):
            xs += [pos[s][0], pos[d][0], None]
            ys += [pos[s][1], pos[d][1], None]
        return go.Scatter(x=xs, y=ys, mode="lines", name=name, hoverinfo="skip",
                          line=dict(width=width, color=color))

    def node_trace(sub, name, color, size):
        hover = []
        for r in sub.itertuples(index=False):
            text = f"Account {r.account}<br>fraud score {r.score:.0%}"
            if show_truth:
                text += "<br>truly laundering: " + ("yes" if r.is_laundering else "no")
            hover.append(text)
        return go.Scatter(
            x=[pos[acct][0] for acct in sub["account"]], y=[pos[acct][1] for acct in sub["account"]],
            mode="markers", name=name, text=hover, hoverinfo="text",
            marker=dict(size=size, color=color, line=dict(width=1, color="white")))

    traces = []
    if show_truth:
        is_l = edges["n_laundering"] > 0
        traces.append(line_trace(edges[~is_l], "Money transfer", GREY, 1))
        traces.append(line_trace(edges[is_l], "Laundering transfer (ground truth)", ORANGE, 2.5))
    else:
        traces.append(line_trace(edges, "Money transfer", GREY, 1))
    traces.append(node_trace(nodes[~nodes["is_member"]], "Connected account", GREY, 9))
    traces.append(node_trace(nodes[nodes["is_member"]], "Flagged account", RED, 14))
    if highlight is not None and highlight in pos:
        one = nodes[nodes["account"] == highlight]
        traces.append(go.Scatter(
            x=[pos[highlight][0]], y=[pos[highlight][1]], mode="markers", name="Selected account",
            hoverinfo="skip", marker=dict(size=24, color="rgba(0,0,0,0)", line=dict(width=3, color=BLUE))))
        _ = one
    fig = go.Figure(data=traces)
    fig.update_layout(title=title, height=560, margin=dict(l=0, r=0, t=40, b=0),
                      xaxis=dict(visible=False), yaxis=dict(visible=False),
                      legend=dict(orientation="h", y=-0.05))
    return fig


# ------------------------------------------------------------------ the view
def render(st, go):
    st.sidebar.header("IBM benchmark")
    folder = st.sidebar.text_input("Results folder", default_folder())
    show_truth = st.sidebar.checkbox("Show ground truth (demo only)", value=False)
    if st.sidebar.button("Reload files"):
        st.cache_data.clear()

    st.subheader("IBM anti-money-laundering benchmark (simulated)")
    if not files_ready(folder):
        st.error(f"No results found in '{folder}'. Run the pipeline first (from the ibm folder), then refresh:")
        st.code("cd ibm\npython ibm_pipeline.py HI-Small_Trans.csv --patterns HI-Small_Patterns.txt")
        st.caption("Or type the folder that holds app_summary.json in the sidebar.")
        return

    summary, rings, nodes, edges, accounts = st.cache_data(load_files)(folder)
    kept = summary["kept_model"]
    threshold = float(kept["threshold"])
    st.caption(f"Model shown: {kept['label']} (threshold {threshold:.3f}). Every score is out-of-fold: "
               "each account was scored by a model that never saw its ring in training.")

    tab_over, tab_rings, tab_acct, tab_trade = st.tabs(
        ["Overview", "Suspected rings", "Check an account", "Threshold trade-off"])

    # ---------------------------------------------------------- overview
    with tab_over:
        d = summary["dataset"]
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Transactions", f"{d['transactions']:,}")
        c2.metric("Accounts", f"{d['accounts']:,}")
        c3.metric("Laundering accounts", f"{d['laundering_accounts']:,}")
        c4.metric("Real rings", f"{d['real_rings']:,}" if d["real_rings"] else "n/a")

        st.markdown("**Does the graph help?** (PR-AUC: higher is better; random guessing would score about "
                    f"{d['laundering_accounts'] / d['accounts']:.3f})")
        model_rows = [{
            "Model": m["label"], "PR-AUC": round(m["pr_auc"], 3),
            "Caught": f"{m['caught']:,} of {m['positives']:,}", "False alarms": f"{m['false_alarms']:,}",
            "Precision": pct(m["precision"]), "Recall": pct(m["recall"]), "F1": round(m["f1"], 3),
        } for m in summary["models"]]
        st.dataframe(pd.DataFrame(model_rows), hide_index=True)

        ring_rows, per_type = [], {}
        for label, r in summary["rings"].items():
            has_truth = r.get("found") is not None
            ring_rows.append({
                "Model": label, "Flagged accounts": f"{r['flagged']:,}", "Suspected rings": f"{r['suspected']:,}",
                "Real rings found": f"{r['found']:,} of {r['true_rings']:,}" if has_truth else "n/a",
                "Members recovered": pct(r["recovered"]) if has_truth else "n/a",
                "Suspected rings that are real": f"{r['pure']:,} of {r['suspected']:,}" if has_truth else "n/a",
            })
            if r.get("per_type"):
                per_type[label.split(":")[0]] = r["per_type"]
        st.markdown("**Ring detection**")
        st.dataframe(pd.DataFrame(ring_rows), hide_index=True)
        st.caption("A real ring counts as found when at least 60% of its members land in one suspected ring.")

        if per_type:
            patterns = sorted(next(iter(per_type.values())).keys())
            fig = go.Figure(data=[
                go.Bar(name=model, x=[p.title() for p in patterns],
                       y=[100 * vals[p][0] / vals[p][1] if vals[p][1] else 0 for p in patterns])
                for model, vals in per_type.items()
            ])
            fig.update_layout(title="Real rings found, by laundering pattern", barmode="group", height=380,
                              yaxis=dict(title="% of real rings found", range=[0, 100]),
                              margin=dict(l=0, r=0, t=40, b=0), legend=dict(orientation="h", y=-0.2))
            st.plotly_chart(fig)

    # ---------------------------------------------------------- rings
    with tab_rings:
        if rings.empty:
            st.info("No suspected rings were found at this threshold.")
        else:
            view = pd.DataFrame({
                "Ring": rings["ring"], "Flagged accounts": rings["size"],
                "Average fraud score": (100 * rings["avg_score"]).round(0).astype(int).astype(str) + "%",
            })
            if show_truth:
                view["Share truly laundering"] = (100 * rings["share_truly_laundering"]).round(0).astype(int).astype(str) + "%"
                view["Closest real pattern"] = rings["matched_type"].replace("", "none")
            st.dataframe(view, hide_index=True)

            choice = st.selectbox("Look at a ring", list(rings["ring"]))
            info = rings[rings["ring"] == choice].iloc[0]
            ring_nodes = nodes[nodes["ring"] == choice]
            ring_edges = edges[edges["ring"] == choice]
            st.plotly_chart(draw_ring(go, ring_nodes, ring_edges, show_truth,
                                      title=f"{choice}: {int(info['size'])} linked flagged accounts"))
            note = (f"Showing the {int(info['shown'])} highest-scoring of {int(info['size'])} flagged accounts"
                    if info["shown"] < info["size"] else f"Showing all {int(info['size'])} flagged accounts")
            st.caption(note + " plus their closest neighbours. Red = flagged accounts, grey = accounts they trade with."
                       + (" Orange lines are transfers that really were laundering." if show_truth else ""))

            members = ring_nodes[ring_nodes["is_member"]].merge(accounts, on="account", how="left", suffixes=("", "_acct"))
            members = members.sort_values("score", ascending=False).head(30)
            table = pd.DataFrame({
                "Account": members["account"],
                "Fraud score": (100 * members["score"]).round(0).astype(int).astype(str) + "%",
                "Main signal": [explain_account(r)[0] if pd.notna(r.get("n_sent")) else ""
                                for _, r in members.iterrows()],
            })
            st.markdown("**Flagged accounts in this ring**")
            st.dataframe(table, hide_index=True)

    # ---------------------------------------------------------- one account
    with tab_acct:
        top = accounts.sort_values("score", ascending=False).head(500)
        acct = st.selectbox("Account (the 500 highest-scoring accounts)", list(top["account"]))
        row = accounts[accounts["account"] == acct].iloc[0]
        a1, a2, a3 = st.columns(3)
        a1.metric("Fraud probability", pct(float(row["score"])))
        a2.metric("Suspected ring", row["ring"] if row["ring"] else "none drawn")
        a3.metric("Money sent / received", f"{int(row['n_sent'])} / {int(row['n_recv'])} payments")
        if row["score"] >= threshold:
            st.error("⚠️ Flagged as suspicious")
        else:
            st.success("✅ Below the flag threshold")
        st.markdown("**Signals**")
        for reason in explain_account(row):
            st.markdown(f"- {reason}")
        if show_truth:
            st.caption("Ground truth: " + ("takes part in laundering" if row["is_laundering"] else "not laundering"))
        if row["ring"]:
            ring_nodes = nodes[nodes["ring"] == row["ring"]]
            ring_edges = edges[edges["ring"] == row["ring"]]
            st.plotly_chart(draw_ring(go, ring_nodes, ring_edges, show_truth, highlight=acct,
                                      title=f"Account {acct} inside {row['ring']}"))

    # ---------------------------------------------------------- trade-off
    with tab_trade:
        rows = summary["tradeoff"]
        has_rings = rows and rows[0].get("rings_found") is not None
        table = pd.DataFrame([{
            "Threshold": r["threshold"], "Flagged": f"{r['flagged']:,}",
            "Caught": f"{r['caught']:,} of {r['positives']:,}", "False alarms": f"{r['false_alarms']:,}",
            "Precision": pct(r["precision"]), "Recall": pct(r["recall"]),
            "Real rings found": f"{r['rings_found']:,} of {r['true_rings']:,}" if has_rings else "n/a",
        } for r in rows])
        st.markdown(f"**Trade-off for {kept['label']}**")
        st.dataframe(table, hide_index=True)
        if rows:
            xs = [r["threshold"] for r in rows]
            lines = [go.Scatter(x=xs, y=[r["precision"] for r in rows], mode="lines+markers", name="Precision"),
                     go.Scatter(x=xs, y=[r["recall"] for r in rows], mode="lines+markers", name="Recall")]
            if has_rings:
                lines.append(go.Scatter(x=xs, y=[r["rings_found"] / r["true_rings"] for r in rows],
                                        mode="lines+markers", name="Real rings found"))
            fig = go.Figure(data=lines)
            fig.update_layout(title="Raising the threshold: more precise, but fewer fraud accounts and rings caught",
                              height=380, xaxis=dict(title="Threshold"),
                              yaxis=dict(title="Share", range=[0, 1]),
                              margin=dict(l=0, r=0, t=40, b=0), legend=dict(orientation="h", y=-0.25))
            st.plotly_chart(fig)
        st.caption("A low threshold flags many accounts and catches most laundering but swamps investigators with "
                   "false alarms; a high threshold is precise but misses much of the laundering. The best-balance "
                   "threshold was chosen on these same scores, so it is slightly optimistic.")
