"""
Shared graph helpers used by detect_rings.py (training) and app.py (demo).

Graph idea:
  * nodes   = accounts
  * "transfer" edges = money moved between two accounts
  * "device" edges   = two accounts used the same device
Fraud rings show up as tight clusters of suspicious accounts joined by both kinds of edges.
"""
from itertools import combinations

import networkx as nx
import numpy as np
import pandas as pd

# Features that need no graph at all (what a normal per-account model would see)
BASELINE_FEATURES = [
    "account_age_days", "n_sent", "n_recv",
    "log_total_sent", "log_total_recv", "log_mean_amount",
]
# Features that only exist because we look at connections
GRAPH_FEATURES = [
    "n_devices", "max_device_share", "share_partners",
    "in_deg", "out_deg", "n_neighbors", "reciprocity", "clustering", "pagerank",
    "pass_through", "loop_size", "short_cycles",
    "nbr_mean_age", "nbr_young_frac",
]


# ------------------------------------------------------------------ loading / graph building
def load_data(data_dir="data"):
    accounts = pd.read_csv(f"{data_dir}/accounts.csv")
    devices = pd.read_csv(f"{data_dir}/devices.csv")
    tx = pd.read_csv(f"{data_dir}/transactions.csv")
    return accounts, devices, tx


def build_graphs(accounts, devices, tx):
    """Return (G_tx, G_dev, G_all).

    G_tx  : directed, edge attrs n (number of transfers) and total (money moved)
    G_dev : undirected, accounts that share a device
    G_all : undirected union; edge attrs transfer (bool) and device (bool)
    """
    ids = accounts["account_id"].tolist()

    G_tx = nx.DiGraph()
    G_tx.add_nodes_from(ids)
    agg = tx.groupby(["src", "dst"])["amount"].agg(["size", "sum"]).reset_index()
    for r in agg.itertuples(index=False):
        G_tx.add_edge(int(r.src), int(r.dst), n=int(r.size), total=float(r.sum))

    G_dev = nx.Graph()
    G_dev.add_nodes_from(ids)
    for device, members in devices.groupby("device_id")["account_id"]:
        members = [int(m) for m in members]
        for u, v in combinations(members, 2):
            G_dev.add_edge(u, v, device=device)

    G_all = nx.Graph()
    G_all.add_nodes_from(ids)
    for u, v in G_tx.edges:
        G_all.add_edge(u, v, transfer=True, device=False)
    for u, v in G_dev.edges:
        if G_all.has_edge(u, v):
            G_all[u][v]["device"] = True
        else:
            G_all.add_edge(u, v, transfer=False, device=True)
    return G_tx, G_dev, G_all


# ------------------------------------------------------------------ features
def compute_features(accounts, devices, tx, G_tx, G_dev, G_all):
    """One row per account. Uses NO fraud labels, only behaviour and connections."""
    ids = accounts["account_id"].tolist()
    f = pd.DataFrame(index=pd.Index(ids, name="account_id"))
    age = accounts.set_index("account_id")["account_age_days"]
    f["account_age_days"] = age

    sent = tx.groupby("src")["amount"].agg(["size", "sum"]).rename(
        columns={"size": "n_sent", "sum": "total_sent"})
    recv = tx.groupby("dst")["amount"].agg(["size", "sum"]).rename(
        columns={"size": "n_recv", "sum": "total_recv"})
    f = f.join(sent).join(recv).fillna(0)

    n_tx = (f["n_sent"] + f["n_recv"]).replace(0, np.nan)
    f["log_total_sent"] = np.log1p(f["total_sent"])
    f["log_total_recv"] = np.log1p(f["total_recv"])
    f["log_mean_amount"] = np.log1p((f["total_sent"] + f["total_recv"]) / n_tx).fillna(0)

    # device features
    f["n_devices"] = devices.groupby("account_id")["device_id"].nunique()
    dev_size = devices.groupby("device_id")["account_id"].transform("size")
    f["max_device_share"] = devices.assign(s=dev_size).groupby("account_id")["s"].max()
    f["share_partners"] = pd.Series(dict(G_dev.degree()))

    # transfer-graph features
    G_u = G_tx.to_undirected()
    f["in_deg"] = pd.Series(dict(G_tx.in_degree()))
    f["out_deg"] = pd.Series(dict(G_tx.out_degree()))
    f["n_neighbors"] = pd.Series(dict(G_all.degree()))
    f["clustering"] = pd.Series(nx.clustering(G_u))
    f["pagerank"] = pd.Series(nx.pagerank(G_tx, weight="total"))

    recip = {}
    for a in ids:
        succ = set(G_tx.successors(a))
        recip[a] = len(succ & set(G_tx.predecessors(a))) / len(succ) if succ else 0.0
    f["reciprocity"] = pd.Series(recip)

    hi = np.maximum(f["total_sent"], f["total_recv"])
    lo = np.minimum(f["total_sent"], f["total_recv"])
    f["pass_through"] = (lo / hi.replace(0, np.nan)).fillna(0)  # ~1 = money just passes through

    # money loops: strongly connected groups among the biggest transfers
    totals = np.array([d["total"] for _, _, d in G_tx.edges(data=True)])
    cutoff = np.percentile(totals, 95) if len(totals) else np.inf
    H = nx.DiGraph()
    H.add_nodes_from(ids)
    H.add_edges_from((u, v) for u, v, d in G_tx.edges(data=True) if d["total"] >= cutoff)
    loop = {a: 1 for a in ids}
    for comp in nx.strongly_connected_components(H):
        for a in comp:
            loop[a] = len(comp)
    f["loop_size"] = pd.Series(loop)

    short = {a: 0 for a in ids}
    for cyc in nx.simple_cycles(G_tx, length_bound=5):
        if len(cyc) >= 3:
            for a in cyc:
                short[a] += 1
    f["short_cycles"] = pd.Series(short)

    # what do my neighbours look like? (one round of "message passing" by hand)
    age_d = age.to_dict()
    mean_age, young_frac = {}, {}
    for a in ids:
        nbr_ages = [age_d[n] for n in G_all.neighbors(a)]
        mean_age[a] = float(np.mean(nbr_ages)) if nbr_ages else 0.0
        young_frac[a] = float(np.mean([x < 60 for x in nbr_ages])) if nbr_ages else 0.0
    f["nbr_mean_age"] = pd.Series(mean_age)
    f["nbr_young_frac"] = pd.Series(young_frac)

    return f.fillna(0)[BASELINE_FEATURES + GRAPH_FEATURES]


# ------------------------------------------------------------------ rings
def find_rings(G_all, flagged_ids, min_size=3):
    """Group flagged accounts that are connected to each other. Each group = one suspected ring."""
    sub = G_all.subgraph(flagged_ids)
    comps = [sorted(c) for c in nx.connected_components(sub) if len(c) >= min_size]
    return sorted(comps, key=len, reverse=True)


def describe_ring(members, G_tx, devices, scores=None):
    members = list(members)
    sub = G_tx.subgraph(members)
    internal = sum(d["n"] for _, _, d in sub.edges(data=True))
    amount = sum(d["total"] for _, _, d in sub.edges(data=True))
    dev_counts = devices[devices["account_id"].isin(members)].groupby("device_id").size()
    loops = [len(c) for c in nx.strongly_connected_components(sub)] or [1]
    return {
        "size": len(members),
        "avg_score": float(np.mean([scores[m] for m in members])) if scores is not None else np.nan,
        "shared_devices": int((dev_counts >= 2).sum()),
        "internal_transfers": int(internal),
        "internal_amount": round(float(amount), 2),
        "largest_money_loop": int(max(loops)),
    }


def match_truth(members, accounts):
    """Demo only: which real ring does this group mostly overlap, and how pure is it?"""
    rid = accounts.set_index("account_id").loc[list(members), "ring_id"]
    rid = rid[rid >= 0]
    if rid.empty:
        return -1, 0.0
    top = rid.value_counts()
    return int(top.index[0]), float(top.iloc[0] / len(members))


def evaluate_rings(pred_rings, accounts, found_cutoff=0.6, pure_cutoff=0.6):
    """Compare predicted groups with the real planted rings."""
    truth = {int(r): set(g["account_id"]) for r, g in accounts[accounts["ring_id"] >= 0].groupby("ring_id")}
    pred_sets = [set(p) for p in pred_rings]
    recalls = []
    for members in truth.values():
        best = max((len(members & p) for p in pred_sets), default=0)
        recalls.append(best / len(members))
    pure = sum(
        1 for p in pred_sets
        if truth and max(len(p & m) for m in truth.values()) / len(p) >= pure_cutoff
    )
    return {
        "true_rings": len(truth),
        "rings_found": int(sum(r >= found_cutoff for r in recalls)),
        "avg_member_recall": float(np.mean(recalls)) if recalls else 0.0,
        "predicted_groups": len(pred_sets),
        "groups_that_are_real_rings": int(pure),
    }


# ------------------------------------------------------------------ explanations / drawing
def explain_account(row):
    """Plain-language reasons from one row of the feature table."""
    reasons = []
    if row["share_partners"] >= 3:
        reasons.append(f"Shares a device with {int(row['share_partners'])} other accounts")
    if row["loop_size"] >= 3:
        reasons.append(f"Sits in a loop of {int(row['loop_size'])} accounts passing large sums in a circle")
    if row["pass_through"] >= 0.85 and row["log_total_sent"] > np.log1p(500):
        reasons.append("Money passes straight through (amount received is about the amount sent)")
    if row["account_age_days"] < 60:
        reasons.append(f"Very new account ({int(row['account_age_days'])} days old)")
    if row["nbr_young_frac"] >= 0.5:
        reasons.append("Most of its connections are also brand-new accounts")
    return reasons or ["No single strong signal; the score comes from a mix of features"]


def neighborhood_layout(G_all, members, max_neighbors=40, seed=42):
    """Positions for drawing `members` plus their closest outside neighbours."""
    members = [m for m in members if m in G_all]
    mset = set(members)
    counts = {}
    for m in members:
        for nb in G_all.neighbors(m):
            if nb not in mset:
                counts[nb] = counts.get(nb, 0) + 1
    neighbors = [n for n, _ in sorted(counts.items(), key=lambda kv: -kv[1])[:max_neighbors]]
    sub = G_all.subgraph(members + neighbors)
    pos = nx.spring_layout(sub, seed=seed)
    nodes = [{"id": n, "x": float(pos[n][0]), "y": float(pos[n][1]), "is_member": n in mset}
             for n in sub.nodes]
    edges = [{"u": u, "v": v, "transfer": bool(d.get("transfer")), "device": bool(d.get("device"))}
             for u, v, d in sub.edges(data=True)]
    return {"nodes": nodes, "edges": edges}
