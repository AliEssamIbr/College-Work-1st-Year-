"""
Extra pieces for ibm_pipeline.py:
  * more account features (amounts, timing, bursts, counterparties, currencies)
  * a "new account" suspicion prior that fades as an account behaves normally
  * probability calibration (turns model scores into real probabilities)
  * a neural network, plain and graph-aware (SIGN-style: neighbourhood averages fed to an MLP)
"""
import numpy as np
import pandas as pd
from scipy import sparse
from sklearn.isotonic import IsotonicRegression
from sklearn.model_selection import StratifiedGroupKFold
from sklearn.neural_network import MLPClassifier

# own activity only: added to BOTH the "no graph" and "with graph" sets so the comparison stays fair
EXTRA_OWN = [
    "log_std_sent", "round_frac_sent", "amount_variety_sent", "night_frac", "weekend_frac",
    "log_min_gap_hours", "burst_frac", "max_tx_per_hour", "log_in_out_ratio", "first_is_recv",
    "log_hold_hours", "cur_mismatch_frac", "n_active_days",
]
# uses who the account deals with: only in the graph set
EXTRA_GRAPH = ["n_partner_banks", "partner_diversity"]


# ---------------------------------------------------------------------------- features
def _count_distinct(owner, other, n):
    """Per owner: number of distinct values of `other`."""
    k = np.unique(owner.astype(np.int64) * (int(other.max()) + 1) + other)
    return np.bincount(k // (int(other.max()) + 1), minlength=n).astype(float)


def _max_repeat(owner, bucket, n):
    """Per owner: the most events that fall in one bucket (e.g. transactions in a single hour)."""
    width = int(bucket.max()) + 1
    k, c = np.unique(owner.astype(np.int64) * width + bucket, return_counts=True)
    return pd.Series(c).groupby(k // width).max().reindex(np.arange(n), fill_value=0).to_numpy().astype(float)


def compute_extra_features(a, n, f):
    """a = arrays from to_arrays, f = the account features already computed. Returns a DataFrame (index 0..n-1)."""
    src, dst, amt, hours = a["src"], a["dst"], a["amt"], a["hours"]
    out = pd.DataFrame(index=np.arange(n))
    n_sent = np.bincount(src, minlength=n).astype(float)
    n_recv = np.bincount(dst, minlength=n).astype(float)
    n_all = np.maximum(n_sent + n_recv, 1)
    safe_sent = np.maximum(n_sent, 1)

    # ----- amounts of what the account sends
    la = np.log1p(amt)
    mean = np.bincount(src, weights=la, minlength=n) / safe_sent
    var = np.bincount(src, weights=la ** 2, minlength=n) / safe_sent - mean ** 2
    out["log_std_sent"] = np.sqrt(np.maximum(var, 0))
    out["round_frac_sent"] = np.bincount(src, weights=(amt == np.round(amt)).astype(float), minlength=n) / safe_sent
    variety = pd.DataFrame({"s": src, "a": amt}).drop_duplicates().groupby("s").size()
    out["amount_variety_sent"] = variety.reindex(np.arange(n), fill_value=0).to_numpy() / safe_sent

    # ----- every event an account takes part in (as sender or receiver)
    acc = np.concatenate([src, dst])
    t = np.concatenate([hours, hours])
    hod = np.concatenate([a["hod"], a["hod"]])
    dow = np.concatenate([a["dow"], a["dow"]])
    out["night_frac"] = np.bincount(acc, weights=(hod < 6).astype(float), minlength=n) / n_all
    out["weekend_frac"] = np.bincount(acc, weights=(dow >= 5).astype(float), minlength=n) / n_all

    order = np.lexsort((t, acc))
    acc_s, t_s = acc[order], t[order]
    same = acc_s[1:] == acc_s[:-1]
    gaps, gap_owner = np.diff(t_s)[same], acc_s[1:][same]
    min_gap = pd.Series(gaps).groupby(gap_owner).min().reindex(np.arange(n))
    out["log_min_gap_hours"] = np.log1p(min_gap.fillna(24 * 30).to_numpy())  # no second event: treat as a long gap
    out["burst_frac"] = np.bincount(gap_owner, weights=(gaps < 1.0).astype(float), minlength=n) / np.maximum(n_all - 1, 1)
    out["max_tx_per_hour"] = _max_repeat(acc, np.floor(t).astype(np.int64), n)

    # ----- flow shape
    out["log_in_out_ratio"] = (f["log_total_recv"] - f["log_total_sent"]).to_numpy()
    first_send = pd.Series(hours).groupby(src).min().reindex(np.arange(n)).to_numpy()
    first_recv = pd.Series(hours).groupby(dst).min().reindex(np.arange(n)).to_numpy()
    has_s, has_r = ~np.isnan(first_send), ~np.isnan(first_recv)
    out["first_is_recv"] = (has_r & (~has_s | (first_recv < np.nan_to_num(first_send, nan=np.inf)))).astype(float)
    hold = np.where(has_s & has_r, np.maximum(np.nan_to_num(first_send) - np.nan_to_num(first_recv), 0), 0)
    out["log_hold_hours"] = np.log1p(hold)
    out["cur_mismatch_frac"] = np.bincount(src, weights=a["cur_mismatch"], minlength=n) / safe_sent

    # ----- how many separate days the account has been active
    day = np.floor(t / 24).astype(np.int64)
    out["n_active_days"] = _count_distinct(acc, day, n)

    # ----- counterparties
    partner_bank = np.concatenate([a["to_bank_c"], a["from_bank_c"]])
    out["n_partner_banks"] = _count_distinct(acc, partner_bank, n)
    out["partner_diversity"] = (f["out_partners"] + f["in_partners"]).to_numpy() / n_all
    return out.astype(np.float32)


# ---------------------------------------------------------------------------- new-account suspicion prior
def suspicion_prior(f, pi0=0.05, tau_days=3.0):
    """Every account starts at pi0 suspicion. Each day of activity WITHOUT a red flag removes some of it:
    prior = pi0 * exp(-clean_days / tau). A red flag (money passed straight on, a small loop, big fan-out or
    fan-in) stops the credit, so a suspicious newcomer stays suspicious."""
    red = ((f["forwarded_frac"] >= 0.5) | (f["loop_size"] >= 3) |
           (f["max_out_per_day"] >= 8) | (f["max_in_per_day"] >= 8)).to_numpy()
    clean_days = np.where(red, 0.0, f["n_active_days"].to_numpy())
    return pi0 * np.exp(-clean_days / tau_days)


def apply_prior(p, prior):
    """Combine the model's probability with the prior as two independent chances of being bad."""
    return 1.0 - (1.0 - p) * (1.0 - prior)


# ---------------------------------------------------------------------------- calibration
def calibrate_oof(score, y, groups, folds, seed=42):
    """Turn scores into probabilities. Each account is calibrated by a map fitted on other folds only."""
    out = np.zeros(len(score))
    cv = StratifiedGroupKFold(n_splits=folds, shuffle=True, random_state=seed + 1)
    for tr, te in cv.split(score.reshape(-1, 1), y, groups):
        iso = IsotonicRegression(y_min=0.0, y_max=1.0, out_of_bounds="clip").fit(score[tr], y[tr])
        out[te] = iso.predict(score[te])
    return out


# ---------------------------------------------------------------------------- neural networks
def _signed_log(x):
    return np.sign(x) * np.log1p(np.abs(x))


def prepare_nn_inputs(x):
    """Squash heavy tails and standardise. Uses no labels, so doing it on all accounts leaks nothing."""
    z = _signed_log(np.asarray(x, dtype=np.float64))
    return ((z - z.mean(axis=0)) / (z.std(axis=0) + 1e-9)).astype(np.float32)


def _row_normalise(a):
    deg = np.asarray(a.sum(axis=1)).ravel()
    return sparse.diags(1.0 / np.maximum(deg, 1.0)) @ a


def sign_features(x, adjs):
    """Graph-aware inputs: the account's own features, plus the average of its neighbours' features
    (money-out partners, money-in partners) and of its neighbours' neighbours. No labels are used."""
    a_und, a_out, a_in = adjs
    xs = prepare_nn_inputs(x)
    n_und, n_out, n_in = _row_normalise(a_und), _row_normalise(a_out), _row_normalise(a_in)
    hop1_out, hop1_in = n_out @ xs, n_in @ xs
    hop2 = n_und @ (n_und @ xs)
    return np.hstack([xs, hop1_out, hop1_in, hop2]).astype(np.float32)


def fit_predict_nn(x_train, y_train, x_test, seed=42, neg_per_pos=10, hidden=(128, 64)):
    """Small neural net. Laundering is rare, so each fit keeps all positives and a random sample of the rest."""
    rng = np.random.default_rng(seed)
    pos = np.flatnonzero(y_train == 1)
    neg = np.flatnonzero(y_train == 0)
    neg = rng.choice(neg, size=min(len(neg), neg_per_pos * max(len(pos), 1)), replace=False)
    idx = np.concatenate([pos, neg])
    model = MLPClassifier(hidden_layer_sizes=hidden, alpha=1e-4, early_stopping=True, n_iter_no_change=5,
                          max_iter=60, random_state=seed)
    model.fit(x_train[idx], y_train[idx])
    return model.predict_proba(x_test)[:, 1]
