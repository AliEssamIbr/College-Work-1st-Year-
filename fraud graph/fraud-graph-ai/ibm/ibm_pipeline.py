"""
Fraud / money-laundering ring detection on the IBM AML dataset (Kaggle: ealtman2019).

Input files (from the Kaggle download, e.g. the HI-Small versions):
  HI-Small_Trans.csv      one row per transaction, 11 columns, last one = Is Laundering
  HI-Small_Patterns.txt   (optional) every planted laundering ring, with its pattern type.
                          Used ONLY to score ring detection, never as a model input.

What this script does
  1. Load transactions and turn every bank+account pair into an account number.
  2. Build features for every account:
       - "no graph" features: the account's own activity (counts, amounts, timing)
       - "graph" features: who it trades with (distinct partners, reciprocity, PageRank,
         what its neighbours look like, small money loops, bursts of fan-out / fan-in)
  3. Score every account with models that are tested on groups they never saw in training
     (accounts in the same laundering ring are always held out together).
  4. Flag accounts, group flagged accounts that trade with each other into suspected rings,
     and compare with the real rings from the patterns file.

Account label: an account is "laundering" if it sends or receives at least one transaction
with Is Laundering = 1. Labels are never used to build features.

Run:  python ibm_pipeline.py HI-Small_Trans.csv --patterns HI-Small_Patterns.txt
Quick test on the first 500k rows:  add --max-rows 500000
"""
import argparse
import json
import os
import sys
import time

import numpy as np
import pandas as pd
from scipy import sparse
from scipy.sparse.csgraph import connected_components
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, precision_recall_curve
from sklearn.model_selection import StratifiedGroupKFold
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.utils.class_weight import compute_sample_weight

import extras

COLS = [
    "timestamp", "from_bank", "from_acct", "to_bank", "to_acct",
    "amt_received", "recv_cur", "amt_paid", "pay_cur", "fmt", "is_laundering",
]

BASELINE_FEATURES = [
    "n_sent", "n_recv", "log_total_sent", "log_total_recv", "log_mean_sent", "log_mean_recv",
    "log_max_sent", "pass_through", "n_currencies", "n_formats", "cross_bank_frac",
    "active_days", "tx_per_day",
    # the account's own in -> out timing: money received and passed on within 3 days
    "n_forwarded", "forwarded_frac",
]
GRAPH_FEATURES = [
    "out_partners", "in_partners", "log_und_degree", "reciprocity", "log_pagerank",
    "nbr_mean_log_degree", "nbr_mean_pass_through", "loop_size",
    "max_out_per_day", "max_in_per_day",
]
# aimed at bipartite and stack rings: groups of accounts that all pay (or are paid by) the same set of partners
SHARED_FEATURES = ["shared_out_max", "shared_out_n", "shared_in_max", "shared_in_n"]
GRAPH_FEATURES = GRAPH_FEATURES + SHARED_FEATURES


def stamp(t0, message):
    print(f"[{time.time() - t0:6.1f}s] {message}", flush=True)


# ---------------------------------------------------------------------------- loading
def load_transactions(path, max_rows=None):
    with open(path, encoding="utf-8") as f:
        header = f.readline().strip()
    n_fields = len(header.split(","))
    if n_fields != len(COLS):
        sys.exit(
            f"Expected {len(COLS)} columns but {path} has {n_fields}.\n"
            f"First line: {header[:300]}\n"
            "Send me this line and I will adapt the loader."
        )
    has_header = not header[:4].isdigit()  # a data line would start with a year like 2022
    df = pd.read_csv(
        path, header=0 if has_header else None, names=COLS, nrows=max_rows,
        dtype={"from_bank": str, "from_acct": str, "to_bank": str, "to_acct": str,
               "recv_cur": "category", "pay_cur": "category", "fmt": "category"},
    )
    return df


def to_arrays(df):
    """Turn the table into plain numpy arrays and give every account a number 0..n-1."""
    n_tx = len(df)
    src_key = df["from_bank"] + "_" + df["from_acct"]
    dst_key = df["to_bank"] + "_" + df["to_acct"]
    codes, uniques = pd.factorize(pd.concat([src_key, dst_key], ignore_index=True))
    ts = pd.to_datetime(df["timestamp"], format="%Y/%m/%d %H:%M")
    bank_codes, _ = pd.factorize(pd.concat([df["from_bank"], df["to_bank"]], ignore_index=True))
    hours = ((ts - ts.min()).dt.total_seconds() / 3600.0).to_numpy()
    arrays = {
        "src": codes[:n_tx].astype(np.int64),
        "dst": codes[n_tx:].astype(np.int64),
        "amt": df["amt_paid"].to_numpy(dtype=float),
        "hours": hours,
        "cur": df["pay_cur"].cat.codes.to_numpy().astype(np.int64),
        "fmt": df["fmt"].cat.codes.to_numpy().astype(np.int64),
        "cross_bank": (df["from_bank"] != df["to_bank"]).to_numpy(dtype=float),
        "cur_mismatch": (df["recv_cur"].astype(str) != df["pay_cur"].astype(str)).to_numpy(dtype=float),
        "from_bank_c": bank_codes[:n_tx].astype(np.int64),
        "to_bank_c": bank_codes[n_tx:].astype(np.int64),
        "hod": ts.dt.hour.to_numpy(),
        "dow": ts.dt.dayofweek.to_numpy(),
        "is_laundering": df["is_laundering"].to_numpy(dtype=np.int64),
    }
    return arrays, uniques


def parse_patterns(path, uniques):
    """Read the patterns file: a list of rings, each with a type and a set of account numbers."""
    code_of = {k: i for i, k in enumerate(uniques)}
    attempts, cur = [], None
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line.startswith("BEGIN LAUNDERING ATTEMPT"):
                name = line.split("-", 1)[1].split(":")[0].strip() if "-" in line else "UNKNOWN"
                cur = {"type": name, "accts": set()}
            elif line.startswith("END LAUNDERING ATTEMPT"):
                if cur is not None and cur["accts"]:
                    attempts.append(cur)
                cur = None
            elif cur is not None and line:
                p = line.split(",")
                if len(p) >= 5:
                    for key in (p[1] + "_" + p[2], p[3] + "_" + p[4]):
                        c = code_of.get(key)
                        if c is not None:
                            cur["accts"].add(c)
    return attempts


# ---------------------------------------------------------------------------- features
def max_partners_per_day(x, other, day, n, n_days):
    """For each account: the most different partners it dealt with in a single day."""
    k = np.unique((x * n_days + day) * n + other)
    groups, counts = np.unique(k // n, return_counts=True)
    owner = groups // n_days
    best = pd.Series(counts).groupby(owner).max()
    return best.reindex(np.arange(n), fill_value=0).to_numpy()


def shared_partner_stats(a_node, b_partner, n, cap=30, chunk=20000):
    """Edges go a_node -> b_partner. For every node: the most partners it shares with any one other node, and how
    many other nodes share at least 2 of its partners. In a bipartite ring every sender pays the same receivers,
    so all senders see big overlaps. Very popular partners (more than `cap` nodes use them) are ignored."""
    popularity = np.bincount(b_partner, minlength=n)
    keep = popularity[b_partner] <= cap
    m = sparse.csr_matrix((np.ones(int(keep.sum()), dtype=np.float32), (a_node[keep], b_partner[keep])), shape=(n, n))
    mt = m.T.tocsr()
    best, count = np.zeros(n), np.zeros(n)
    candidates = np.flatnonzero(np.diff(m.indptr) >= 2)  # fewer than 2 partners cannot share 2
    for s in range(0, len(candidates), chunk):
        rows = candidates[s:s + chunk]
        c = (m[rows] @ mt).tocsr()
        owner = np.repeat(np.arange(len(rows)), np.diff(c.indptr))
        data = c.data.copy()
        data[c.indices == rows[owner]] = 0  # a node always overlaps fully with itself
        best[rows] = np.maximum.reduceat(data, c.indptr[:-1])
        count[rows] = np.bincount(owner, weights=(data >= 2).astype(float), minlength=len(rows))
    return best, count


def loop_sizes(src, dst, und_deg, hours, n, hub_cap, window_hours=96, step_hours=24, max_loop=50):
    """Size of the small money loop an account sits in (0 = none).

    Looking at the whole graph at once, almost every account ends up in one giant connected
    blob, which says nothing. So we look at 4-day windows (sliding by 1 day, so a loop lasting
    up to 3 days always fits inside one window), ignore huge hub accounts, and only keep loops
    of 3 to 50 accounts.
    """
    ok = (und_deg[src] <= hub_cap) & (und_deg[dst] <= hub_cap) & (src != dst)
    uu, vv, hh = src[ok], dst[ok], hours[ok]
    best = np.zeros(n)
    for h0 in np.arange(0.0, float(hours.max()) + 1, float(step_hours)):
        m = (hh >= h0) & (hh < h0 + window_hours)
        if not m.any():
            continue
        g = sparse.csr_matrix((np.ones(int(m.sum())), (uu[m], vv[m])), shape=(n, n))
        _, lab = connected_components(g, directed=True, connection="strong")
        size = np.bincount(lab)[lab]
        size = np.where((size >= 3) & (size <= max_loop), size, 0)
        best = np.maximum(best, size)
    return best


def forwarded_counts(src, dst, amt, hours, und_deg, n, hub_cap, max_wait_h=72, lo=0.7, hi=1.05):
    """How many of an account's incoming payments were passed on soon after, for a similar amount.

    ASSUMPTION to check on the real data: laundering passes money along quickly and in roughly
    the same amount. Amounts are not converted between currencies.
    """
    ok = und_deg <= hub_cap
    m_in, m_out = ok[dst], ok[src]
    incoming = pd.DataFrame({"a": dst[m_in], "t_in": hours[m_in], "x_in": amt[m_in], "i": np.flatnonzero(m_in)})
    outgoing = pd.DataFrame({"a": src[m_out], "t_out": hours[m_out], "x_out": amt[m_out]})
    pairs = incoming.merge(outgoing, on="a")
    wait = pairs["t_out"] - pairs["t_in"]
    good = (wait > 0) & (wait <= max_wait_h) & \
        (pairs["x_out"] >= lo * pairs["x_in"]) & (pairs["x_out"] <= hi * pairs["x_in"])
    matched = pairs.loc[good, ["a", "i"]].drop_duplicates()
    return np.bincount(matched["a"].to_numpy(), minlength=n).astype(float)


def pagerank(u, v, w, n, damping=0.85, iters=30):
    out = np.bincount(u, weights=w, minlength=n)
    inv = np.divide(1.0, out, out=np.zeros(n), where=out > 0)
    m = sparse.csr_matrix((w * inv[u], (v, u)), shape=(n, n))
    dangling = out == 0
    r = np.full(n, 1.0 / n)
    for _ in range(iters):
        r = damping * (m @ r + r[dangling].sum() / n) + (1 - damping) / n
    return r


def compute_features(a, n, hub_cap=100):
    src, dst, amt, hours = a["src"], a["dst"], a["amt"], a["hours"]
    f = pd.DataFrame(index=np.arange(n))

    # ----- no-graph features: the account's own activity
    n_sent = np.bincount(src, minlength=n).astype(float)
    n_recv = np.bincount(dst, minlength=n).astype(float)
    tot_sent = np.bincount(src, weights=amt, minlength=n)
    tot_recv = np.bincount(dst, weights=amt, minlength=n)
    n_all = np.maximum(n_sent + n_recv, 1)
    hi, lo = np.maximum(tot_sent, tot_recv), np.minimum(tot_sent, tot_recv)
    pass_through = np.divide(lo, hi, out=np.zeros(n), where=hi > 0)

    both = np.concatenate([src, dst])
    both_t = np.concatenate([hours, hours])
    stats = pd.DataFrame({
        "a": both, "t": both_t,
        "cur": np.concatenate([a["cur"], a["cur"]]),
        "fmt": np.concatenate([a["fmt"], a["fmt"]]),
    }).groupby("a").agg(t_min=("t", "min"), t_max=("t", "max"),
                        n_cur=("cur", "nunique"), n_fmt=("fmt", "nunique"))
    stats = stats.reindex(np.arange(n))
    active_days = ((stats["t_max"] - stats["t_min"]) / 24.0).fillna(0).to_numpy()

    max_sent = pd.Series(amt).groupby(src).max().reindex(np.arange(n), fill_value=0).to_numpy()
    cross = np.bincount(src, weights=a["cross_bank"], minlength=n) + \
        np.bincount(dst, weights=a["cross_bank"], minlength=n)

    f["n_sent"], f["n_recv"] = n_sent, n_recv
    f["log_total_sent"], f["log_total_recv"] = np.log1p(tot_sent), np.log1p(tot_recv)
    f["log_mean_sent"] = np.log1p(tot_sent / np.maximum(n_sent, 1))
    f["log_mean_recv"] = np.log1p(tot_recv / np.maximum(n_recv, 1))
    f["log_max_sent"] = np.log1p(max_sent)
    f["pass_through"] = pass_through
    f["n_currencies"] = stats["n_cur"].fillna(0).to_numpy()
    f["n_formats"] = stats["n_fmt"].fillna(0).to_numpy()
    f["cross_bank_frac"] = cross / n_all
    f["active_days"] = active_days
    f["tx_per_day"] = n_all / (active_days + 1.0)

    # ----- graph features: who the account trades with
    key = src * n + dst
    uk, inv = np.unique(key, return_inverse=True)
    u, v = uk // n, uk % n
    w = np.bincount(inv, minlength=len(uk)).astype(float)
    keep = u != v
    u, v, w, uk = u[keep], v[keep], w[keep], uk[keep]

    out_deg = np.bincount(u, minlength=n).astype(float)
    in_deg = np.bincount(v, minlength=n).astype(float)
    recip_edge = np.isin(v * n + u, uk).astype(float)
    reciprocity = np.bincount(u, weights=recip_edge, minlength=n) / np.maximum(out_deg, 1)

    adj = sparse.csr_matrix((np.ones(len(u)), (u, v)), shape=(n, n))
    adj = adj + adj.T
    adj.data[:] = 1.0
    und_deg = np.asarray(adj.sum(axis=1)).ravel()
    safe_deg = np.maximum(und_deg, 1)
    nbr_mean_log_deg = (adj @ np.log1p(und_deg)) / safe_deg
    nbr_mean_pass = (adj @ pass_through) / safe_deg

    day = (hours // 24).astype(np.int64)
    n_days = int(day.max()) + 1
    loop = loop_sizes(src, dst, und_deg, hours, n, hub_cap)
    fwd = forwarded_counts(src, dst, amt, hours, und_deg, n, hub_cap)
    f["n_forwarded"] = fwd
    f["forwarded_frac"] = fwd / np.maximum(n_recv, 1)
    f["out_partners"], f["in_partners"] = out_deg, in_deg
    f["log_und_degree"] = np.log1p(und_deg)
    f["reciprocity"] = reciprocity
    f["log_pagerank"] = np.log1p(pagerank(u, v, w, n) * n)
    f["nbr_mean_log_degree"] = nbr_mean_log_deg
    f["nbr_mean_pass_through"] = nbr_mean_pass
    f["loop_size"] = loop
    f["max_out_per_day"] = max_partners_per_day(src, dst, day, n, n_days)
    f["max_in_per_day"] = max_partners_per_day(dst, src, day, n, n_days)

    so_max, so_n = shared_partner_stats(u, v, n)
    si_max, si_n = shared_partner_stats(v, u, n)
    f["shared_out_max"], f["shared_out_n"] = np.log1p(so_max), np.log1p(so_n)
    f["shared_in_max"], f["shared_in_n"] = np.log1p(si_max), np.log1p(si_n)

    edges = (u, v)
    return f[BASELINE_FEATURES + GRAPH_FEATURES].astype(np.float32), edges


# ---------------------------------------------------------------------------- modelling
def fit_predict(kind, x_train, y_train, x_test, seed=42):
    if kind == "Neural Net":
        return extras.fit_predict_nn(x_train, y_train, x_test, seed)
    if kind == "Logistic Regression":
        model = make_pipeline(StandardScaler(), LogisticRegression(class_weight="balanced", max_iter=500))
        model.fit(x_train, y_train)
    else:
        model = HistGradientBoostingClassifier(max_iter=200, learning_rate=0.1, random_state=seed)
        model.fit(x_train, y_train, sample_weight=compute_sample_weight("balanced", y_train))
    return model.predict_proba(x_test)[:, 1]


def out_of_fold(kind, x, y, groups, folds, seed=42):
    """Each account is scored by a model that never saw its group (ring) during training."""
    oof = np.zeros(len(y))
    cv = StratifiedGroupKFold(n_splits=folds, shuffle=True, random_state=seed)
    for tr, te in cv.split(x, y, groups):
        oof[te] = fit_predict(kind, x[tr], y[tr], x[te], seed)
    return oof


# ---------------------------------------------------------------------------- second stage
NEIGHBOR_FEATURES = [
    "stage1_score", "nbr_mean_score", "nbr_max_score", "nbr_flagged_count", "nbr_flagged_frac",
    "out_nbr_max_score", "in_nbr_max_score", "nbr2_mean_score",
]


def build_adjacency(edges, n):
    """Sparse 0/1 link matrices: any direction, money out, money in."""
    u, v = edges
    a_out = sparse.csr_matrix((np.ones(len(u)), (u, v)), shape=(n, n))
    a_in = a_out.T.tocsr()
    a_und = (a_out + a_in).tocsr()
    a_und.data[:] = 1.0
    return a_und, a_out, a_in


def row_max(a, values):
    """For every row of the 0/1 matrix a: the largest value among its linked accounts (0 if none)."""
    m = sparse.csr_matrix((values[a.indices], a.indices, a.indptr), shape=a.shape)
    return m.max(axis=1).toarray().ravel()


def neighbor_score_features(score, thr, adjs):
    """What do an account's neighbours look like according to the first-stage scores?"""
    a_und, a_out, a_in = adjs
    deg = np.maximum(np.asarray(a_und.sum(axis=1)).ravel(), 1)
    flagged = (score >= thr).astype(float)
    mean_nb = (a_und @ score) / deg
    count = a_und @ flagged
    return np.column_stack([
        score,
        mean_nb,                      # average score of the accounts it is linked to
        row_max(a_und, score),        # the most suspicious account it is linked to
        count,                        # how many of its links are flagged
        count / deg,                  # ... and as a share of all its links
        row_max(a_out, score),        # most suspicious account it SENDS money to
        row_max(a_in, score),         # most suspicious account it RECEIVES money from
        (a_und @ mean_nb) / deg,      # two steps away
    ]).astype(np.float32)


def two_stage_oof(kind, x1, y, groups, folds, inner_folds, adjs, seed=42):
    """Out-of-fold scores from a two-stage model, with no label ever leaking into the test fold.

    For every outer test fold:
      1. Train stage 1 on the other folds. Accounts in those folds get scores from an inner
         cross-validation (so a score never comes from a model that saw that account's label);
         accounts in the test fold are scored by the stage-1 model trained on all the other folds.
      2. Turn those scores into neighbour features.
      3. Train stage 2 on the other folds, score the test fold.
    Rings are held out together at both levels.
    """
    n = len(y)
    oof = np.zeros(n)
    outer = StratifiedGroupKFold(n_splits=folds, shuffle=True, random_state=seed)
    for tr, te in outer.split(x1, y, groups):
        s1 = np.zeros(n)
        inner = StratifiedGroupKFold(n_splits=inner_folds, shuffle=True, random_state=seed + 1)
        for itr, ite in inner.split(x1[tr], y[tr], groups[tr]):
            s1[tr[ite]] = fit_predict(kind, x1[tr[itr]], y[tr[itr]], x1[tr[ite]], seed)
        s1[te] = fit_predict(kind, x1[tr], y[tr], x1[te], seed)
        thr = best_f1_threshold(y[tr], s1[tr])
        x2 = np.hstack([x1, neighbor_score_features(s1, thr, adjs)])
        oof[te] = fit_predict(kind, x2[tr], y[tr], x2[te], seed)
    return oof


def best_f1_threshold(y, p):
    prec, rec, thr = precision_recall_curve(y, p)
    f1 = 2 * prec[:-1] * rec[:-1] / (prec[:-1] + rec[:-1] + 1e-12)
    return float(thr[int(np.argmax(f1))])


def prf(y, p, t):
    pred = p >= t
    tp = int((pred & (y == 1)).sum())
    fp = int((pred & (y == 0)).sum())
    fn = int((~pred & (y == 1)).sum())
    prec = tp / (tp + fp) if tp + fp else 0.0
    rec = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
    return prec, rec, f1, tp, fp, fn


# ---------------------------------------------------------------------------- rings
def group_flagged(edges, flagged, n):
    """Connect flagged accounts that trade with each other. Returns a group number per account."""
    u, v = edges
    mask = flagged[u] & flagged[v]
    g = sparse.csr_matrix((np.ones(mask.sum()), (u[mask], v[mask])), shape=(n, n))
    n_comp, lab = connected_components(g, directed=False)
    return n_comp, lab


def evaluate_rings(lab, n_comp, flagged, attempts, ring_of, min_size, cutoff=0.6):
    flagged_idx = np.flatnonzero(flagged)
    size = np.bincount(lab[flagged_idx], minlength=n_comp)
    valid = size >= min_size

    per_type, recalls = {}, []
    for att in attempts:
        members = np.fromiter(att["accts"], dtype=np.int64)
        fm = members[flagged[members]]
        best = 0
        if len(fm):
            labs = lab[fm]
            labs = labs[valid[labs]]
            if len(labs):
                best = np.bincount(labs).max()
        recall = best / len(members)
        recalls.append(recall)
        found, total = per_type.get(att["type"], (0, 0))
        per_type[att["type"]] = (found + int(recall >= cutoff), total + 1)

    # how many suspected rings are mostly made of one real ring?
    sel = flagged_idx[valid[lab[flagged_idx]]]
    df = pd.DataFrame({"comp": lab[sel], "ring": ring_of[sel]})
    real = df[df["ring"] >= 0].groupby(["comp", "ring"]).size().groupby("comp").max()
    pure = int((real / size[real.index.to_numpy()] >= cutoff).sum())
    n_groups = int(valid.sum())
    return {
        "true_rings": len(attempts),
        "rings_found": int(sum(r >= cutoff for r in recalls)),
        "avg_member_recall": float(np.mean(recalls)) if recalls else 0.0,
        "predicted_groups": n_groups,
        "groups_that_are_real_rings": pure,
        "per_type": per_type,
        "valid": valid,
        "size": size,
    }


def flagged_eval(edges, n, flagged, attempts, ring_of, min_size):
    """Group an already chosen set of flagged accounts into suspected rings and score them against the real rings."""
    n_comp, lab = group_flagged(edges, flagged, n)
    if attempts:
        ev = evaluate_rings(lab, n_comp, flagged, attempts, ring_of, min_size)
    else:
        size = np.bincount(lab[flagged], minlength=n_comp)
        valid = size >= min_size
        ev = {"valid": valid, "size": size, "predicted_groups": int(valid.sum())}
    return flagged, lab, ev


def ring_eval(edges, n, score, thr, attempts, ring_of, min_size):
    """Flag accounts at one fixed threshold, group them into suspected rings, score against the real rings."""
    return flagged_eval(edges, n, score >= thr, attempts, ring_of, min_size)


def adaptive_groups(edges, n, p, target, floor=0.2):
    """Per-group probability threshold. p must be real probabilities (calibrated).
    1. Seeds: accounts with p >= target. Linked seeds form a group.
    2. Each group may also take in directly linked accounts with p >= floor, best first, for as long as the
       group's average probability (its expected precision) stays at or above `target`.
    So a group full of near-certain accounts can absorb weaker members, while a group with a single
    borderline seed cannot. Returns the flagged accounts and the lowest probability admitted in each group."""
    seeds = p >= target
    n_comp, lab = group_flagged(edges, seeds, n)
    seed_idx = np.flatnonzero(seeds)
    if len(seed_idx) == 0:
        return seeds, np.array([])
    u, v = edges
    m1 = seeds[u] & ~seeds[v] & (p[v] >= floor)
    m2 = seeds[v] & ~seeds[u] & (p[u] >= floor)
    cand = np.concatenate([v[m1], u[m2]])
    owner = np.concatenate([lab[u[m1]], lab[v[m2]]])
    flagged = seeds.copy()
    groups_used = np.unique(lab[seed_idx])
    cut = {g: target for g in groups_used}
    if len(cand):
        pairs = (pd.DataFrame({"acc": cand, "g": owner}).groupby(["acc", "g"]).size().reset_index(name="c")
                 .sort_values(["acc", "c"], ascending=[True, False]).drop_duplicates("acc"))
        pairs["p"] = p[pairs["acc"].to_numpy()]
        pairs = pairs.sort_values(["g", "p"], ascending=[True, False])
        seed_sum = np.bincount(lab[seed_idx], weights=p[seed_idx], minlength=n_comp)
        seed_cnt = np.bincount(lab[seed_idx], minlength=n_comp)
        g_arr = pairs["g"].to_numpy()
        running = pairs.groupby("g")["p"].cumsum().to_numpy()
        count = pairs.groupby("g").cumcount().to_numpy() + 1
        keep = (seed_sum[g_arr] + running) / (seed_cnt[g_arr] + count) >= target
        flagged[pairs["acc"].to_numpy()[keep]] = True
        for g, lo in pairs[keep].groupby("g")["p"].min().items():
            cut[g] = min(lo, target)
    return flagged, np.array([cut[g] for g in groups_used])


# ---------------------------------------------------------------------------- files for the app
APP_ACCOUNT_COLUMNS = [
    "n_sent", "n_recv", "n_forwarded", "forwarded_frac", "loop_size", "max_out_per_day", "max_in_per_day",
    "pass_through", "log_total_sent", "log_total_recv", "out_partners", "in_partners", "reciprocity", "active_days",
]


def _json_default(obj):
    if isinstance(obj, np.integer):
        return int(obj)
    if isinstance(obj, np.floating):
        return float(obj)
    if isinstance(obj, np.ndarray):
        return obj.tolist()
    raise TypeError(f"Cannot save {type(obj)} to json")


def export_app_files(out_dir, uniques, a, y, ring_of, attempts, feats, final_oof, final_thr,
                     flagged, lab, valid, edges, n, summary,
                     max_rings=150, max_members=60, max_neighbors=25, top_accounts=3000):
    """Write the small files the Streamlit app reads, so the app never loads millions of transactions.

    app_summary.json   headline numbers, model comparison, ring results, per-pattern results, trade-off table
    app_rings.csv      one row per suspected ring (biggest first)
    app_nodes.csv      the accounts to draw for each ring: its flagged members plus their closest neighbours
    app_edges.csv      the money transfers between those accounts
    app_accounts.csv   scores and features for those accounts and for the top-scored accounts overall
    """
    names = np.asarray(uniques, dtype=object)
    adjs = build_adjacency(edges, n)
    a_und = adjs[0]

    flagged_idx = np.flatnonzero(flagged)
    comps = [m.to_numpy() for comp, m in pd.Series(flagged_idx).groupby(lab[flagged_idx]) if valid[comp]]
    comps.sort(key=lambda m: -len(m))
    comps = comps[:max_rings]

    ring_rows, node_rows, ring_nodes, ring_members = [], [], {}, {}
    for i, members in enumerate(comps, start=1):
        label = f"R{i}"
        shown = members[np.argsort(-final_oof[members])][:max_members]
        neighbors = np.array([], dtype=np.int64)
        parts = [a_und.indices[a_und.indptr[m]:a_und.indptr[m + 1]] for m in shown]
        if parts:
            cand, cnt = np.unique(np.concatenate(parts), return_counts=True)
            outside = ~np.isin(cand, shown)
            cand, cnt = cand[outside], cnt[outside]
            # the neighbours linked to the most ring members first, then the most suspicious
            neighbors = cand[np.lexsort((-final_oof[cand], -cnt))[:max_neighbors]]
        real = ring_of[members]
        real = real[real >= 0]
        matched = attempts[int(pd.Series(real).value_counts().index[0])]["type"] if len(real) and attempts else ""
        ring_rows.append({
            "ring": label, "size": len(members), "shown": len(shown),
            "avg_score": float(final_oof[members].mean()),
            "share_truly_laundering": float(y[members].mean()), "matched_type": matched,
        })
        for idx in shown:
            node_rows.append((label, names[idx], float(final_oof[idx]), True, int(y[idx])))
        for idx in neighbors:
            node_rows.append((label, names[idx], float(final_oof[idx]), False, int(y[idx])))
        ring_nodes[label] = np.concatenate([shown, neighbors]).astype(np.int64)
        ring_members[label] = shown

    pd.DataFrame(ring_rows, columns=["ring", "size", "shown", "avg_score", "share_truly_laundering",
                                     "matched_type"]).to_csv(f"{out_dir}/app_rings.csv", index=False)
    pd.DataFrame(node_rows, columns=["ring", "account", "score", "is_member", "is_laundering"]
                 ).to_csv(f"{out_dir}/app_nodes.csv", index=False)

    # transfers between the drawn accounts, keeping only those that touch a ring member
    edge_cols = ["ring", "src", "dst", "n_tx", "total", "n_laundering"]
    edge_frames = []
    if ring_nodes:
        union = np.unique(np.concatenate(list(ring_nodes.values())))
        inset = np.zeros(n, dtype=bool)
        inset[union] = True
        m = inset[a["src"]] & inset[a["dst"]] & (a["src"] != a["dst"])
        sub = pd.DataFrame({"src": a["src"][m], "dst": a["dst"][m], "amt": a["amt"][m],
                            "laund": a["is_laundering"][m]})
        sub = sub.groupby(["src", "dst"]).agg(
            n_tx=("amt", "size"), total=("amt", "sum"), n_laundering=("laund", "sum")).reset_index()
        s_arr, d_arr = sub["src"].to_numpy(), sub["dst"].to_numpy()
        for label, nodes in ring_nodes.items():
            keep = np.isin(s_arr, nodes) & np.isin(d_arr, nodes) & \
                (np.isin(s_arr, ring_members[label]) | np.isin(d_arr, ring_members[label]))
            part = sub[keep].copy()
            part["src"], part["dst"] = names[part["src"].to_numpy()], names[part["dst"].to_numpy()]
            part.insert(0, "ring", label)
            edge_frames.append(part[edge_cols])
    edges_df = pd.concat(edge_frames, ignore_index=True) if edge_frames else pd.DataFrame(columns=edge_cols)
    edges_df.to_csv(f"{out_dir}/app_edges.csv", index=False)

    # features for the accounts the app can show details for
    nbr = neighbor_score_features(final_oof, final_thr, build_adjacency(edges, n))
    top = np.argsort(-final_oof)[:top_accounts]
    codes = np.unique(np.concatenate([top] + list(ring_nodes.values())))
    acc = feats.iloc[codes][APP_ACCOUNT_COLUMNS].reset_index(drop=True)
    acc.insert(0, "account", names[codes])
    acc.insert(1, "score", final_oof[codes])
    acc.insert(2, "is_laundering", y[codes])
    first_ring = {}
    for label, members in ring_members.items():
        for m in members:
            first_ring.setdefault(int(m), label)
    acc.insert(3, "ring", [first_ring.get(int(c), "") for c in codes])
    for j, col in enumerate(NEIGHBOR_FEATURES[1:], start=1):
        acc[col] = nbr[codes, j]
    acc.to_csv(f"{out_dir}/app_accounts.csv", index=False)

    summary["app"] = {"rings_drawn": len(comps), "max_members": max_members, "max_neighbors": max_neighbors,
                      "accounts_saved": int(len(codes))}
    with open(f"{out_dir}/app_summary.json", "w", encoding="utf-8") as fh:
        json.dump(summary, fh, default=_json_default, indent=1)


# ---------------------------------------------------------------------------- main
def main():
    parser = argparse.ArgumentParser(description="Ring detection on the IBM AML dataset")
    parser.add_argument("transactions", help="e.g. HI-Small_Trans.csv")
    parser.add_argument("--patterns", help="e.g. HI-Small_Patterns.txt (used for scoring only)")
    parser.add_argument("--out-dir", default="results_ibm")
    parser.add_argument("--max-rows", type=int, default=None, help="use only the first N rows (quick test)")
    parser.add_argument("--folds", type=int, default=5)
    parser.add_argument("--min-ring-size", type=int, default=3)
    parser.add_argument("--hub-cap", type=int, default=100,
                        help="accounts with more partners than this are ignored when looking for loops")
    parser.add_argument("--seed", type=int, default=42,
                        help="random seed. Use a different one per run to get ranges; the same seed gives identical results")
    parser.add_argument("--no-shared", action="store_true",
                        help="leave out the shared-partner features (for an A/B comparison against the older model)")
    parser.add_argument("--extra-features", action="store_true",
                        help="add the extra account features (amounts, timing, bursts, banks, currencies)")
    parser.add_argument("--nn", action="store_true",
                        help="also train a neural network: one on own features, one graph-aware (SIGN-style)")
    parser.add_argument("--target-precision", type=float, nargs="*", default=[0.5, 0.6, 0.7, 0.8, 0.9],
                        help="targets for the per-group probability threshold (expected precision of a group)")
    parser.add_argument("--prior-pi0", type=float, default=0.0,
                        help="start-of-life suspicion for every new account (0 = off). e.g. 0.05")
    parser.add_argument("--prior-tau", type=float, default=3.0,
                        help="days of normal activity that shrink the starting suspicion by a factor e")
    parser.add_argument("--skip-stage2", action="store_true",
                        help="skip the second-stage model (much faster)")
    parser.add_argument("--inner-folds", type=int, default=3,
                        help="folds used inside each outer fold to score the first stage honestly")
    args = parser.parse_args()

    os.makedirs(args.out_dir, exist_ok=True)
    if args.no_shared:
        GRAPH_FEATURES[:] = [c for c in GRAPH_FEATURES if c not in SHARED_FEATURES]
    t0 = time.time()
    lines = []

    def log(*parts):
        text = " ".join(str(p) for p in parts)
        print(text, flush=True)
        lines.append(text)

    stamp(t0, "Loading transactions...")
    df = load_transactions(args.transactions, args.max_rows)
    a, uniques = to_arrays(df)
    n = len(uniques)
    y_edge = a["is_laundering"]
    y = np.zeros(n, dtype=np.int64)
    y[a["src"][y_edge == 1]] = 1
    y[a["dst"][y_edge == 1]] = 1
    log(f"Transactions: {len(df):,}   Accounts: {n:,}")
    log(f"Laundering transactions: {int(y_edge.sum()):,} (1 in {len(df) / max(y_edge.sum(), 1):,.0f})")
    log(f"Laundering accounts: {int(y.sum()):,} ({y.mean():.2%} of accounts)")
    del df

    attempts, ring_of = [], np.full(n, -1, dtype=np.int64)
    if args.patterns:
        attempts = parse_patterns(args.patterns, uniques)
        for i, att in enumerate(attempts):
            for c in att["accts"]:
                if ring_of[c] == -1:
                    ring_of[c] = i
        types = pd.Series([att["type"] for att in attempts]).value_counts()
        log(f"Real laundering rings in patterns file: {len(attempts):,}")
        log("  " + ", ".join(f"{k}: {v}" for k, v in types.items()))

    summary = {
        "seed": args.seed,
        "dataset": {
            "transactions": int(len(y_edge)), "accounts": int(n),
            "laundering_transactions": int(y_edge.sum()), "laundering_accounts": int(y.sum()),
            "real_rings": len(attempts),
        },
        "models": [], "rings": {}, "tradeoff": [],
    }

    stamp(t0, "Building features (graph features take the longest)...")
    feats, edges = compute_features(a, n, args.hub_cap)
    extra = extras.compute_extra_features(a, n, feats)
    if args.extra_features:
        feats = pd.concat([feats, extra], axis=1)
        BASELINE_FEATURES.extend(extras.EXTRA_OWN)
        GRAPH_FEATURES.extend(extras.EXTRA_GRAPH)
        log(f"Extra features on: {len(extras.EXTRA_OWN)} own-activity + {len(extras.EXTRA_GRAPH)} graph features added")
    stamp(t0, "Features done.")

    # accounts in the same real ring stay together in one fold; everyone else is bucketed at random
    rng = np.random.default_rng(args.seed)
    groups = np.where(ring_of >= 0, ring_of, 10_000_000 + rng.integers(0, 20_000, n))

    log("\n===== Does the graph help? (grouped cross-validation, PR-AUC) =====")
    log(f"(guessing at random would score about {y.mean():.3f})")
    runs = {}
    for set_name, cols in [("No graph", BASELINE_FEATURES), ("With graph", BASELINE_FEATURES + GRAPH_FEATURES)]:
        x = feats[cols].to_numpy()
        for kind in ["Logistic Regression", "Gradient Boosting"]:
            t1 = time.time()
            oof = out_of_fold(kind, x, y, groups, args.folds, args.seed)
            ap = average_precision_score(y, oof)
            runs[(set_name, kind)] = (ap, oof)
            log(f"{set_name:<11} {kind:<20} PR-AUC = {ap:.3f}   ({time.time() - t1:.0f}s)")

    best_graph = max((k for k in runs if k[0] == "With graph"), key=lambda k: runs[k][0])
    best_base = max((k for k in runs if k[0] == "No graph"), key=lambda k: runs[k][0])
    kind1 = best_graph[1]
    models = {
        "No graph: " + best_base[1]: runs[best_base][1],
        "With graph: " + kind1: runs[best_graph][1],
    }

    if args.nn:
        stamp(t0, "Neural networks...")
        adjs = build_adjacency(edges, n)
        x_plain = feats[BASELINE_FEATURES].to_numpy()
        x_sign = extras.sign_features(feats[BASELINE_FEATURES + GRAPH_FEATURES].to_numpy(), adjs)
        for label, x_nn in [("No graph: Neural Net", extras.prepare_nn_inputs(x_plain)),
                            ("Graph neural net (SIGN)", x_sign)]:
            t1 = time.time()
            oof_nn = out_of_fold("Neural Net", x_nn, y, groups, args.folds, args.seed)
            log(f"{label:<28} PR-AUC = {average_precision_score(y, oof_nn):.3f}   ({time.time() - t1:.0f}s)")
            models[label] = oof_nn

    if not args.skip_stage2:
        stamp(t0, "Second stage (nested cross-validation, this is the slow part)...")
        t1 = time.time()
        x1 = feats[BASELINE_FEATURES + GRAPH_FEATURES].to_numpy()
        oof2 = two_stage_oof(kind1, x1, y, groups, args.folds, args.inner_folds, build_adjacency(edges, n),
                             seed=args.seed)
        log(f"{'Two-stage':<11} {kind1:<20} PR-AUC = {average_precision_score(y, oof2):.3f}   ({time.time() - t1:.0f}s)")
        models["Two-stage: " + kind1] = oof2

    # ----- account level
    log("\n===== Account-level detection at each model's best threshold =====")
    log(f"{'model':<34} {'threshold':>9} {'caught':>12} {'false alarms':>13} {'precision':>10} {'recall':>7} {'F1':>6}")
    thresholds = {}
    for label, p in models.items():
        t = best_f1_threshold(y, p)
        thresholds[label] = t
        prec, rec, f1, tp, fp, fn = prf(y, p, t)
        caught = f"{tp}/{tp + fn}"
        log(f"{label:<34} {t:>9.3f} {caught:>12} {fp:>13} {prec:>10.3f} {rec:>7.3f} {f1:>6.3f}")
        summary["models"].append({
            "label": label, "kind": label.split(":")[0], "pr_auc": float(average_precision_score(y, p)),
            "threshold": t, "caught": tp, "positives": tp + fn, "false_alarms": fp,
            "precision": prec, "recall": rec, "f1": f1,
        })

    # the model we keep: the best one that uses connections
    graph_models = {k: v for k, v in models.items() if not k.startswith("No graph")}
    final_label = max(graph_models, key=lambda k: average_precision_score(y, graph_models[k]))
    final_oof, final_thr = models[final_label], thresholds[final_label]
    log(f"\nModel kept for the results below and the saved files: {final_label}")

    # ----- rings
    log("\n===== Ring detection (each model at its own best threshold) =====")
    log(f"{'model':<34} {'threshold':>9} {'flagged':>8} {'suspected rings':>16} {'real rings found':>17} "
        f"{'members recovered':>18} {'rings that are real':>20}")
    evs = {}
    for label, p in graph_models.items():
        flagged, lab, ev = ring_eval(edges, n, p, thresholds[label], attempts, ring_of, args.min_ring_size)
        evs[label] = ev
        if attempts:
            found = f"{ev['rings_found']}/{ev['true_rings']}"
            real = f"{ev['groups_that_are_real_rings']}/{ev['predicted_groups']}"
            recovered = f"{ev['avg_member_recall']:.1%}"
        else:
            found, real, recovered = "n/a", "n/a", "n/a"
        log(f"{label:<34} {thresholds[label]:>9.3f} {int(flagged.sum()):>8,} {ev['predicted_groups']:>16,} "
            f"{found:>17} {recovered:>18} {real:>20}")
        summary["rings"][label] = {
            "threshold": thresholds[label], "flagged": int(flagged.sum()), "suspected": int(ev["predicted_groups"]),
            "found": ev.get("rings_found"), "true_rings": ev.get("true_rings"),
            "recovered": ev.get("avg_member_recall"), "pure": ev.get("groups_that_are_real_rings"),
            "per_type": {k: list(v) for k, v in ev.get("per_type", {}).items()},
        }
    if attempts:
        log("(real rings found = at least 60% of the ring's members grouped together; "
            "rings that are real = suspected rings made mostly of one real ring)")
        labels = list(evs)
        log("\nReal rings found per laundering pattern:")
        log(f"  {'pattern':<16}" + "".join(f"{lbl.split(':')[0]:>16}" for lbl in labels))
        for name in sorted(evs[labels[0]]["per_type"]):
            cells = []
            for lbl in labels:
                f_, t_ = evs[lbl]["per_type"][name]
                cells.append(f"{f_}/{t_} ({f_ / t_:.0%})")
            log(f"  {name:<16}" + "".join(f"{c:>16}" for c in cells))

    # ----- trade-off table for the model we keep
    log(f"\n===== Trade-off table for the kept model: {final_label} =====")
    log(f"{'threshold':>9} {'flagged':>8} {'caught':>12} {'false alarms':>13} {'precision':>10} {'recall':>7} {'rings found':>12}")
    for t in [0.5, 0.7, 0.8, 0.9, 0.95, 0.98]:
        prec, rec, f1, tp, fp, fn = prf(y, final_oof, t)
        flagged, lab, ev = ring_eval(edges, n, final_oof, t, attempts, ring_of, args.min_ring_size)
        rings = f"{ev['rings_found']}/{ev['true_rings']}" if attempts else "n/a"
        caught = f"{tp}/{tp + fn}"
        log(f"{t:>9} {int(flagged.sum()):>8,} {caught:>12} {fp:>13} {prec:>10.3f} {rec:>7.3f} {rings:>12}")
        summary["tradeoff"].append({
            "threshold": t, "flagged": int(flagged.sum()), "caught": tp, "positives": tp + fn,
            "false_alarms": fp, "precision": prec, "recall": rec,
            "rings_found": ev.get("rings_found"), "true_rings": ev.get("true_rings"),
        })
    log("(the best-F1 threshold above was picked on these same scores, so treat it as slightly optimistic)")

    # ----- probabilities, the new-account prior, and the per-group threshold
    log("\n===== Probabilities and per-group thresholds (kept model) =====")
    cal = extras.calibrate_oof(final_oof, y, groups, args.folds, args.seed)
    prior_frame = pd.concat([feats[["forwarded_frac", "loop_size", "max_out_per_day", "max_in_per_day"]],
                             extra[["n_active_days"]]], axis=1)
    log(f"Calibrated to real probabilities. PR-AUC {average_precision_score(y, final_oof):.3f} -> "
        f"{average_precision_score(y, cal):.3f} (ties from calibration can shift it a little)")
    log(f"Average calibrated probability {cal.mean():.4f} vs real laundering rate {y.mean():.4f}")

    log("\nNew-account prior: start every account at pi0, fade it by exp(-clean_days / tau)")
    log(f"{'pi0':>6} {'tau':>5} {'PR-AUC':>8} {'recall@fixed 1% flagged':>25}")
    top = max(int(0.01 * n), 1)
    base_hit = y[np.argsort(-cal)[:top]].sum() / max(y.sum(), 1)
    log(f"{'none':>6} {'':>5} {average_precision_score(y, cal):>8.3f} {base_hit:>25.3f}")
    prior_rows = []
    for pi0 in [0.02, 0.05, 0.1]:
        for tau in [1.0, 3.0, 7.0]:
            adj = extras.apply_prior(cal, extras.suspicion_prior(prior_frame, pi0, tau))
            hit = y[np.argsort(-adj)[:top]].sum() / max(y.sum(), 1)
            log(f"{pi0:>6} {tau:>5} {average_precision_score(y, adj):>8.3f} {hit:>25.3f}")
            prior_rows.append({"pi0": pi0, "tau": tau, "pr_auc": float(average_precision_score(y, adj)), "recall_top1pct": float(hit)})
    prob = cal
    if args.prior_pi0 > 0:
        prob = extras.apply_prior(cal, extras.suspicion_prior(prior_frame, args.prior_pi0, args.prior_tau))
        log(f"-> prior applied for the group thresholds below: pi0={args.prior_pi0}, tau={args.prior_tau}")
    summary["prior_grid"] = prior_rows

    log("\nPer-group threshold: a group keeps adding linked accounts while its average probability stays >= target")
    log(f"{'target':>7} {'flagged':>8} {'caught':>12} {'false alarms':>13} {'precision':>10} {'recall':>7} "
        f"{'groups':>7} {'rings found':>12} {'groups real':>12} {'cut-offs min/median/max':>26}")
    summary["adaptive"] = []
    for target in args.target_precision:
        fl, cuts = adaptive_groups(edges, n, prob, target)
        prec, rec, f1, tp, fp, fn = prf(y, fl.astype(float), 0.5)
        fl, lab_a, ev_a = flagged_eval(edges, n, fl, attempts, ring_of, args.min_ring_size)
        found = f"{ev_a['rings_found']}/{ev_a['true_rings']}" if attempts else "n/a"
        real = f"{ev_a['groups_that_are_real_rings']}/{ev_a['predicted_groups']}" if attempts else "n/a"
        spread = f"{cuts.min():.2f}/{np.median(cuts):.2f}/{cuts.max():.2f}" if len(cuts) else "n/a"
        log(f"{target:>7} {int(fl.sum()):>8,} {f'{tp}/{tp + fn}':>12} {fp:>13} {prec:>10.3f} {rec:>7.3f} "
            f"{ev_a['predicted_groups']:>7} {found:>12} {real:>12} {spread:>26}")
        summary["adaptive"].append({
            "target": target, "flagged": int(fl.sum()), "caught": tp, "positives": tp + fn, "false_alarms": fp,
            "precision": prec, "recall": rec, "groups": int(ev_a["predicted_groups"]),
            "rings_found": ev_a.get("rings_found"), "true_rings": ev_a.get("true_rings"),
            "groups_real": ev_a.get("groups_that_are_real_rings"),
            "cutoff_min": float(cuts.min()) if len(cuts) else None,
            "cutoff_median": float(np.median(cuts)) if len(cuts) else None,
            "cutoff_max": float(cuts.max()) if len(cuts) else None,
        })
    log("(targets are tuned and scored on the same out-of-fold scores, so treat them as slightly optimistic)")

    # ----- save results for the kept model
    flagged, lab, ev = ring_eval(edges, n, final_oof, final_thr, attempts, ring_of, args.min_ring_size)
    valid = ev["valid"]
    scores = pd.Series(final_oof)
    flagged_idx = np.flatnonzero(flagged)
    ring_rows = []
    for comp, members in pd.Series(flagged_idx).groupby(lab[flagged_idx]):
        if not valid[comp]:
            continue
        members = members.to_numpy()
        row = {
            "ring": int(comp), "size": len(members),
            "avg_score": float(scores.iloc[members].mean()),
            "share_truly_laundering": float(y[members].mean()),
        }
        real = ring_of[members]
        real = real[real >= 0]
        row["matches_real_ring_type"] = (
            attempts[int(pd.Series(real).value_counts().index[0])]["type"] if len(real) and attempts else ""
        )
        row["accounts"] = " ".join(str(uniques[m]) for m in members[:30])
        ring_rows.append(row)
    ring_df = pd.DataFrame(ring_rows).sort_values("size", ascending=False) if ring_rows else pd.DataFrame()
    ring_df.to_csv(f"{args.out_dir}/rings.csv", index=False)

    keep = (final_oof >= final_thr * 0.5) | (y == 1)
    pd.DataFrame({
        "account": uniques[keep], "fraud_probability": final_oof[keep], "is_laundering": y[keep],
        "ring_group": np.where(flagged[keep], lab[keep], -1),
    }).to_csv(f"{args.out_dir}/accounts_scored.csv", index=False)
    with open(f"{args.out_dir}/metrics.txt", "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))

    summary["kept_model"] = {"label": final_label, "threshold": final_thr}
    summary["min_ring_size"] = args.min_ring_size
    export_app_files(args.out_dir, uniques, a, y, ring_of, attempts, feats, final_oof, final_thr,
                     flagged, lab, valid, edges, n, summary)
    stamp(t0, f"Done. Results saved in {args.out_dir}/")


if __name__ == "__main__":
    main()
