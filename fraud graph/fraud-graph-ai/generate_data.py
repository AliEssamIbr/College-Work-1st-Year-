"""
Synthetic data generator for fraud RING detection.

There is no public dataset with labeled fraud rings, so we build one. That also means
we know the ground truth (who is in which ring), so we can measure how many rings the
AI actually finds.

What it creates (30 days of activity):
  * Normal accounts that mostly send money to a few contacts in their own community.
  * Households that share a device, plus a few public devices (internet cafes) used by many
    unrelated people. These are "hard negatives": shared devices alone do NOT mean fraud.
  * Fraud rings: 5-12 mostly-new accounts that
      - move ordinary-sized amounts around in a loop within a short burst,
      - often share 1-2 devices (every 4th ring hides its devices to be harder to catch),
      - add a few small "camouflage" transfers with normal accounts.

Output files (in data/):
  accounts.csv      account_id, account_age_days, is_fraud, ring_id   (-1 = not in a ring)
  devices.csv       account_id, device_id
  transactions.csv  src, dst, amount, timestamp (hours since start)

Run:  python generate_data.py
"""
import argparse
import os

import numpy as np
import pandas as pd

HOURS = 30 * 24


def generate(n_normal=3000, n_rings=12, seed=42):
    rng = np.random.default_rng(seed)

    ages, ring_of = {}, {}
    dev_rows, tx_rows = [], []
    counter = {"dev": 0}

    def new_device():
        counter["dev"] += 1
        return counter["dev"] - 1

    def normal_age():
        return float(np.clip(rng.lognormal(6.0, 1.0), 20, 3650))

    # ---------------------------------------------------------------- normal accounts
    normal_ids = list(range(n_normal))
    for a in normal_ids:
        ages[a] = float(rng.uniform(3, 60)) if rng.random() < 0.25 else normal_age()
        ring_of[a] = -1

    # devices: 10% of people live in a household (2-4 accounts) sharing one device
    order = rng.permutation(normal_ids).tolist()
    i = 0
    while i < len(order):
        size = int(rng.integers(2, 5)) if rng.random() < 0.10 else 1
        device = new_device()
        for a in order[i:i + size]:
            dev_rows.append((a, device))
        i += size
    # some people also own a second personal device
    for a in normal_ids:
        if rng.random() < 0.10:
            dev_rows.append((a, new_device()))
    # public devices used by 20-40 unrelated people
    for _ in range(4):
        device = new_device()
        for a in rng.choice(normal_ids, size=int(rng.integers(20, 40)), replace=False):
            dev_rows.append((int(a), device))

    # normal transfers: each account has 3-7 contacts, mostly inside its own community
    n_comm = max(1, n_normal // 30)
    comm = rng.integers(0, n_comm, n_normal)
    pools = [np.where(comm == c)[0] for c in range(n_comm)]
    # 8% are busy "business" accounts: many more transfers, bigger amounts, customers from everywhere.
    # They make large, busy accounts look normal, so size and volume alone can't spot fraud.
    is_business = rng.random(n_normal) < 0.08
    for a in normal_ids:
        pool = pools[comm[a]]
        contacts = set()
        want = 15 if is_business[a] else int(rng.integers(3, 8))
        while len(contacts) < want:
            if not is_business[a] and rng.random() < 0.8 and len(pool) > 1:
                b = int(rng.choice(pool))
            else:
                b = int(rng.integers(0, n_normal))
            if b != a:
                contacts.add(b)
        contacts = list(contacts)
        n_out = int(rng.poisson(40 if is_business[a] else 10))
        mu = 5.0 if is_business[a] else 3.5
        for _ in range(n_out):
            b = contacts[int(rng.integers(len(contacts)))]
            tx_rows.append((a, b, float(rng.lognormal(mu, 1.0)), float(rng.uniform(0, HOURS))))

    # ---------------------------------------------------------------- fraud rings
    next_id = n_normal
    for r in range(n_rings):
        size = int(rng.integers(5, 13))
        members = list(range(next_id, next_id + size))
        next_id += size

        shares_devices = (r % 4 != 3)
        ring_devices = [new_device() for _ in range(int(rng.integers(1, 3)))]
        for a in members:
            ring_of[a] = r
            # most fraud accounts are new, but some are older (hijacked) accounts
            ages[a] = float(rng.uniform(1, 45)) if rng.random() < 0.5 else normal_age()
            if shares_devices and rng.random() < 0.6:
                dev_rows.append((a, ring_devices[int(rng.integers(len(ring_devices)))]))
            else:
                dev_rows.append((a, new_device()))

        # money goes around the ring several times in a short burst
        loop = [int(x) for x in rng.permutation(members)]
        start = float(rng.uniform(0, HOURS - 96))
        window = float(rng.uniform(24, 72))
        amount = float(rng.lognormal(4.8, 0.6))  # ordinary-sized transfers: the loop is the clue, not the amount
        for _ in range(int(rng.integers(3, 7))):
            for k, a in enumerate(loop):
                b = loop[(k + 1) % size]
                tx_rows.append((a, b, amount * float(rng.uniform(0.95, 1.0)),
                                start + float(rng.uniform(0, window))))
            amount *= 0.97
        # a few extra transfers inside the ring
        for _ in range(size):
            a, b = rng.choice(members, 2, replace=False)
            tx_rows.append((int(a), int(b), float(rng.lognormal(4.5, 0.7)),
                            start + float(rng.uniform(0, window))))
        # camouflage: small transfers with ordinary accounts
        for a in members:
            for _ in range(int(rng.integers(2, 7))):
                other = int(rng.integers(0, n_normal))
                pair = (a, other) if rng.random() < 0.5 else (other, a)
                tx_rows.append((pair[0], pair[1], float(rng.lognormal(3.5, 1.0)),
                                float(rng.uniform(0, HOURS))))

    # ---------------------------------------------------------------- shuffle ids so position leaks nothing
    n_total = next_id
    new_id = rng.permutation(n_total)

    accounts = pd.DataFrame({
        "account_id": [int(new_id[a]) for a in range(n_total)],
        "account_age_days": [int(round(ages[a])) for a in range(n_total)],
        "is_fraud": [int(ring_of[a] >= 0) for a in range(n_total)],
        "ring_id": [ring_of[a] for a in range(n_total)],
    }).sort_values("account_id").reset_index(drop=True)

    devices = pd.DataFrame(
        [(int(new_id[a]), d) for a, d in dev_rows], columns=["account_id", "device_id"]
    ).drop_duplicates().sort_values(["account_id", "device_id"]).reset_index(drop=True)

    tx = pd.DataFrame(
        [(int(new_id[a]), int(new_id[b]), round(amt, 2), round(t, 2)) for a, b, amt, t in tx_rows],
        columns=["src", "dst", "amount", "timestamp"],
    ).sort_values("timestamp").reset_index(drop=True)

    return accounts, devices, tx


def main():
    parser = argparse.ArgumentParser(description="Generate synthetic fraud-ring data")
    parser.add_argument("--n-normal", type=int, default=3000)
    parser.add_argument("--n-rings", type=int, default=12)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", default="data")
    args = parser.parse_args()

    accounts, devices, tx = generate(args.n_normal, args.n_rings, args.seed)
    os.makedirs(args.out, exist_ok=True)
    accounts.to_csv(f"{args.out}/accounts.csv", index=False)
    devices.to_csv(f"{args.out}/devices.csv", index=False)
    tx.to_csv(f"{args.out}/transactions.csv", index=False)

    print(f"Accounts: {len(accounts)}  (fraud: {accounts['is_fraud'].sum()}, "
          f"rings: {accounts[accounts.ring_id >= 0]['ring_id'].nunique()})")
    print(f"Devices rows: {len(devices)}   Transactions: {len(tx)}")
    print(f"Saved to {args.out}/")


if __name__ == "__main__":
    main()
