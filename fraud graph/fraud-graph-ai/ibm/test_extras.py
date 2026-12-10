"""Hand-checked tests for the new pieces. Run: python test_extras.py"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import numpy as np, pandas as pd
import extras
from ibm_pipeline import adaptive_groups

# ---- extra features on 5 transactions among 3 accounts (0, 1, 2); hours are relative
a = {
    "src": np.array([0, 0, 1, 2, 0]), "dst": np.array([1, 2, 2, 0, 1]),
    "amt": np.array([100.0, 100.5, 40.0, 7.0, 100.0]),
    "hours": np.array([0.0, 0.5, 30.0, 50.0, 55.0]),
    "hod": np.array([0, 0, 6, 2, 7]), "dow": np.array([0, 0, 1, 2, 5]),
    "cur_mismatch": np.array([0.0, 1.0, 0.0, 0.0, 0.0]),
    "from_bank_c": np.array([0, 0, 1, 2, 0]), "to_bank_c": np.array([1, 2, 2, 0, 1]),
}
n = 3
f = pd.DataFrame({"log_total_sent": np.log1p([300.5, 40.0, 7.0]), "log_total_recv": np.log1p([7.0, 200.0, 140.5]),
                  "out_partners": [2, 1, 1], "in_partners": [1, 1, 2]})
e = extras.compute_extra_features(a, n, f)
assert abs(e.loc[0, "round_frac_sent"] - 2 / 3) < 1e-6          # sends 100, 100.5, 100 -> two round
assert abs(e.loc[0, "amount_variety_sent"] - 2 / 3) < 1e-6      # two different amounts in three sends
# account 0 events: hours 0, 0.5, 50, 55 -> days {0, 2} -> 2 distinct days
assert e.loc[0, "n_active_days"] == 2, e.loc[0, "n_active_days"]
assert abs(e.loc[0, "log_min_gap_hours"] - np.log1p(0.5)) < 1e-5  # closest two events of account 0: 0 and 0.5
assert e.loc[0, "max_tx_per_hour"] == 2                           # two events in hour 0
assert e.loc[0, "first_is_recv"] == 0 and e.loc[1, "first_is_recv"] == 1
assert abs(e.loc[0, "night_frac"] - 3 / 4) < 1e-6                # hod 0, 0, 2 are night; 7 is not
assert e.loc[0, "n_partner_banks"] == 2                          # account 0 deals with banks 1, 2 and 0->(from_bank of 3rd) ...
print("extra features ok")

# ---- per-group threshold: edges are (u, v) transfers
edges = (np.array([0, 1, 2, 2, 4, 4, 6]), np.array([1, 2, 3, 5, 5, 7, 7]))  # 0-1-2 seeds, 3 and 5 hang off 2; 4 seed with 5, 7
p = np.array([.95, .95, .95, .6, .85, .3, 0, .6])
# group A seeds 0,1,2 (mean .95): joiner 3 (p=.6) -> mean .8625 ok; joiner 5 (p=.3) -> not a candidate for A and linked to seed 4 too
flagged, cuts = adaptive_groups(edges, 8, p, target=0.8, floor=0.2)
assert flagged[3], "strong group should absorb a .6 member"
assert not flagged[7], "a lone seed (4, p=.85) must not absorb a .6 member: (.85+.6)/2 = .725 < .8"
assert not flagged[5]
assert sorted(np.round(cuts, 2)) == [0.6, 0.8], cuts  # group A cut-off .6, group of seed 4 stays at the target
print("per-group threshold ok", np.round(sorted(cuts), 2))

# ---- prior fades with clean days, stays when there is a red flag
fr = pd.DataFrame({"forwarded_frac": [0, 0, 0.9], "loop_size": [0, 0, 0], "max_out_per_day": [0, 0, 0],
                   "max_in_per_day": [0, 0, 0], "n_active_days": [0, 10, 10]})
pr = extras.suspicion_prior(fr, pi0=0.1, tau_days=3.0)
assert abs(pr[0] - 0.1) < 1e-9 and pr[1] < 0.004 and abs(pr[2] - 0.1) < 1e-9, pr
assert abs(extras.apply_prior(np.array([0.5]), np.array([0.1]))[0] - 0.55) < 1e-9
print("prior ok", np.round(pr, 4))
