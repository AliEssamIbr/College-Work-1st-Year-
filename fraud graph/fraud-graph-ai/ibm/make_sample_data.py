"""
Makes a SMALL fake dataset in exactly the same file format as the IBM AML Kaggle files,
so the pipeline can be tested in seconds without the 500 MB download.

The numbers it produces mean nothing about the real dataset. It only checks that the code runs.

Run:  python make_sample_data.py          -> sample/Sample_Trans.csv and sample/Sample_Patterns.txt
"""
import argparse
import os

import numpy as np
import pandas as pd

CURRENCIES = ["US Dollar", "Euro", "Yuan", "Yen", "Bitcoin"]
FORMATS = ["ACH", "Cheque", "Credit Card", "Wire", "Cash", "Reinvestment"]
START = pd.Timestamp("2022-09-01")


def fmt_time(hours):
    return (START + pd.to_timedelta(hours, unit="h")).strftime("%Y/%m/%d %H:%M")


def main(out_dir="sample", n_acct=20000, n_normal=200000, n_rings=60, seed=7):
    rng = np.random.default_rng(seed)
    bank_pool = np.array([f"{b:06d}" for b in rng.choice(100000, 40, replace=False)])
    bank = bank_pool[rng.integers(0, len(bank_pool), n_acct)]
    acct = np.array([f"8{i:08X}" for i in rng.permutation(n_acct)])

    # normal activity: a few busy "hub" accounts, most accounts quiet
    pop = rng.pareto(1.5, n_acct) + 1
    p = pop / pop.sum()
    src = rng.choice(n_acct, n_normal, p=p)
    dst = rng.choice(n_acct, n_normal, p=p)
    keep = src != dst
    src, dst = src[keep], dst[keep]
    amt = np.round(rng.lognormal(7.0, 1.5, len(src)), 2)
    cur = rng.choice(len(CURRENCIES), len(src), p=[0.5, 0.25, 0.1, 0.1, 0.05])
    fmt = rng.integers(0, len(FORMATS), len(src))
    hrs = rng.uniform(0, 240, len(src))
    normal = pd.DataFrame({"src": src, "dst": dst, "amt": amt, "cur": cur, "fmt": fmt, "h": hrs, "y": 0})

    ring_edges, blocks = [], []
    kinds = ["CYCLE", "FAN-OUT", "FAN-IN", "SCATTER-GATHER", "GATHER-SCATTER", "BIPARTITE", "STACK"]
    for r in range(n_rings):
        kind = kinds[r % len(kinds)]
        pick = lambda k: rng.choice(n_acct, k, replace=False)
        if kind == "CYCLE":
            m = pick(int(rng.integers(4, 10)))
            edges = [(m[i], m[(i + 1) % len(m)]) for i in range(len(m))]
        elif kind == "FAN-OUT":
            m = pick(int(rng.integers(8, 17)) + 1)
            edges = [(m[0], x) for x in m[1:]]
        elif kind == "FAN-IN":
            m = pick(int(rng.integers(8, 17)) + 1)
            edges = [(x, m[0]) for x in m[1:]]
        elif kind == "SCATTER-GATHER":
            k = int(rng.integers(5, 11))
            m = pick(k + 2)
            edges = [(m[0], x) for x in m[1:-1]] + [(x, m[-1]) for x in m[1:-1]]
        elif kind == "BIPARTITE":
            a_n, b_n = int(rng.integers(3, 7)), int(rng.integers(3, 7))
            m = pick(a_n + b_n)
            edges = [(m[i], m[a_n + j]) for i in range(a_n) for j in range(b_n) if rng.random() < 0.6]
        elif kind == "STACK":
            sizes = [int(rng.integers(3, 6)) for _ in range(3)]
            m = pick(sum(sizes))
            layers = np.split(m, np.cumsum(sizes)[:-1])
            edges = [(x, y_) for l1, l2 in zip(layers, layers[1:]) for x in l1 for y_ in l2 if rng.random() < 0.6]
        else:
            k = int(rng.integers(5, 9))
            m = pick(2 * k + 1)
            edges = [(x, m[0]) for x in m[1:k + 1]] + [(m[0], x) for x in m[k + 1:]]
        t0 = rng.uniform(0, 200)
        c, f_ = int(rng.integers(0, len(CURRENCIES))), int(rng.integers(0, len(FORMATS)))
        base = float(rng.lognormal(9, 1))
        lines = []
        for (a_, b_) in edges:
            h = t0 + rng.uniform(0, 60)
            a_amt = round(base * rng.uniform(0.7, 1.0), 2)
            ring_edges.append((a_, b_, a_amt, c, f_, h, 1))
            lines.append(f"{fmt_time(h)},{bank[a_]},{acct[a_]},{bank[b_]},{acct[b_]},{a_amt},"
                         f"{CURRENCIES[c]},{a_amt},{CURRENCIES[c]},{FORMATS[f_]},1")
        blocks.append((kind, lines))
        # camouflage: ring members also make ordinary payments
        for node in set(x for e in edges for x in e):
            for _ in range(int(rng.integers(2, 7))):
                other = int(rng.integers(0, n_acct))
                if other == node:
                    continue
                s_, d_ = (node, other) if rng.random() < 0.5 else (other, node)
                ring_edges.append((s_, d_, round(float(rng.lognormal(7.0, 1.5)), 2),
                                   int(rng.integers(0, len(CURRENCIES))), int(rng.integers(0, len(FORMATS))),
                                   rng.uniform(0, 240), 0))

    ring_df = pd.DataFrame(ring_edges, columns=["src", "dst", "amt", "cur", "fmt", "h", "y"])
    allx = pd.concat([normal, ring_df], ignore_index=True).sort_values("h").reset_index(drop=True)

    trans = pd.DataFrame({
        "Timestamp": fmt_time(allx["h"].to_numpy()),
        "From Bank": bank[allx["src"]], "Account": acct[allx["src"]],
        "To Bank": bank[allx["dst"]], "Account.1": acct[allx["dst"]],
        "Amount Received": allx["amt"], "Receiving Currency": np.array(CURRENCIES)[allx["cur"]],
        "Amount Paid": allx["amt"], "Payment Currency": np.array(CURRENCIES)[allx["cur"]],
        "Payment Format": np.array(FORMATS)[allx["fmt"]], "Is Laundering": allx["y"],
    })
    os.makedirs(out_dir, exist_ok=True)
    # real file has two columns both named "Account"; we do the same
    header = "Timestamp,From Bank,Account,To Bank,Account,Amount Received,Receiving Currency," \
             "Amount Paid,Payment Currency,Payment Format,Is Laundering"
    with open(f"{out_dir}/Sample_Trans.csv", "w", encoding="utf-8", newline="") as fh:
        fh.write(header + "\n")
        trans.to_csv(fh, header=False, index=False)
    with open(f"{out_dir}/Sample_Patterns.txt", "w", encoding="utf-8") as fh:
        for kind, lines in blocks:
            fh.write(f"BEGIN LAUNDERING ATTEMPT - {kind}:  Sample pattern\n")
            fh.write("\n".join(lines) + "\n")
            fh.write(f"END LAUNDERING ATTEMPT - {kind}\n\n")
    print(f"Wrote {len(trans):,} transactions and {len(blocks)} rings to {out_dir}/")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out-dir", default="sample")
    parser.add_argument("--rings", type=int, default=60)
    args = parser.parse_args()
    main(args.out_dir, n_rings=args.rings)
