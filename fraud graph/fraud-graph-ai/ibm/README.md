# IBM AML dataset pipeline

Ring detection on the IBM "Transactions for Anti Money Laundering" data (Kaggle: `ealtman2019`).
Paper: https://arxiv.org/abs/2306.16424 . The data is simulated by IBM, with no real transactions.

## 1. Get the data
Download from Kaggle and unzip. Start with the **HI-Small** files (smallest, most laundering):
- `HI-Small_Trans.csv`: all transactions (about 5 million rows, 515K accounts)
- `HI-Small_Patterns.txt`: every planted laundering ring with its pattern type

The patterns file is only used to *score* ring detection, never to train the model.

## 2. Run
```
pip install -r ../requirements.txt
python ibm_pipeline.py HI-Small_Trans.csv --patterns HI-Small_Patterns.txt
```
- First time, test on a slice: add `--max-rows 500000` (the cut-off may split some rings, so scores are lower).
- Expect several minutes to build features and a few more for the models.
- If it stops with "Expected 11 columns", send the first line of the file it prints.

Results go to `results_ibm/`:
- `metrics.txt`: all the numbers for the slides
- `rings.csv`: suspected rings (size, average score, which real pattern type they match)
- `accounts_scored.csv`: scores for the accounts with the highest scores plus all laundering accounts
- `app_*.csv` and `app_summary.json`: small files the Streamlit app reads (see "View it in the app")

### Repeated runs
Same seed gives identical results, so for several runs change both the seed and the folder:
```
python ibm_pipeline.py HI-Small_Trans.csv --patterns HI-Small_Patterns.txt --seed 1 --out-dir results_seed1
python ibm_pipeline.py HI-Small_Trans.csv --patterns HI-Small_Patterns.txt --seed 2 --out-dir results_seed2
```
Each folder keeps its own `metrics.txt`, so ranges across runs can be read from them.

### View it in the app
From the project root run `streamlit run app.py`, pick **IBM benchmark** in the sidebar, and type the results
folder (for example `ibm/results_seed1`). Tabs: overview, suspected rings (network drawing), check an account, threshold trade-off.

## 3. Try it without the download
```
python make_sample_data.py
python ibm_pipeline.py sample/Sample_Trans.csv --patterns sample/Sample_Patterns.txt --folds 3
```
The sample is fake and only checks that the code runs. Its numbers mean nothing.

## Second-stage model
After the first model scores every account, a second model also sees what each account's
neighbours look like: the average and highest score among its links, how many of its links are
flagged, the most suspicious account it sends money to or receives money from, and the average
two steps away. An account next to several suspicious accounts is boosted.

- It runs by default and makes the run slower (roughly 5x more model fits). Add `--skip-stage2` to leave it out.
- `--inner-folds 3` (default) controls the honest scoring inside each fold; use 4 for a bit more accuracy and more time.
- No label can leak into the test fold: inside each fold, first-stage scores for training accounts come from an
  inner cross-validation. A test with pure-noise features scored at chance (0.100 vs 0.098 chance level),
  while a naive single-pass version scored slightly above it (0.111).
- The output compares the three models (no graph, graph, two-stage), shows rings found per pattern for both graph models,
  and prints a trade-off table (recall vs false alarms vs rings found at several thresholds).
- `rings.csv` and `accounts_scored.csv` come from the better graph model.

## Shared-partner features (for bipartite and stack rings)
These two patterns were the weakest (about 40% found). In both, groups of accounts all pay the same set of
receivers, or are paid by the same senders. Four features measure that: for each account, the most partners it
shares with any one other account, and how many other accounts share at least 2 of its partners (looking at
who it pays, and at who pays it). Very popular partners are ignored so shops and banks don't count.

- On by default. `python test_shared_features.py` checks them against a brute-force count.
- A/B test on the real data: run once normally and once with `--no-shared` using the **same** `--seed`
  and different `--out-dir` folders; the folds are identical, so any difference comes from the new features.
- The fake sample data cannot judge this (no real difference there). Only the real HI-Small run can.

## Newer options (December)
All off by default, so your earlier runs stay comparable. Use the same `--seed` for an A/B test.

- `--extra-features`: 15 more account features. Amounts (spread, round numbers, variety), timing (night and weekend
  share, shortest gap between events, bursts, busiest hour), flow shape (in/out ratio, whether the first event is
  incoming, how long money is held), currency conversions, active days, and how many banks it deals with.
  The 13 own-activity ones go into both the no-graph and the with-graph sets so the comparison stays fair.
- Per-group probability threshold (always printed, no flag): scores are first calibrated into real probabilities.
  A group is built from accounts at or above a target probability, then also takes in directly linked accounts, best
  first, while the group's average probability stays at or above the target. A group of near-certain accounts can
  absorb weaker members, a lone borderline account cannot, so every group ends up with its own cut-off.
  `--target-precision 0.5 0.7 0.9` picks the targets to compare.
- New-account prior (grid always printed, `--prior-pi0 0.05 --prior-tau 3` applies it to the group thresholds):
  every account starts at a small suspicion, which fades by exp(-clean days / tau). Days with a red flag (money passed
  straight on, a small loop, big fan-out or fan-in) do not count, so a suspicious newcomer stays suspicious.
  The printed table shows whether it actually improves ranking. Check that before turning it on.
- `--nn`: two neural networks, one on the account's own features and one graph-aware (SIGN-style: the account's
  features plus the average features of its neighbours and its neighbours' neighbours, fed to an MLP). It uses
  scikit-learn, so no extra install. A full GraphSAGE needs PyTorch and is not included yet.
- Tests: `python test_extras.py` and `python test_shared_features.py`.

Example: `python ibm_pipeline.py HI-Small_Trans.csv --patterns HI-Small_Patterns.txt --seed 1 --extra-features --nn --out-dir results_v2_seed1`

## How it works
- Account label: an account is "laundering" if it sends or receives any transaction with `Is Laundering = 1`.
- **No-graph features** use only the account's own activity (counts, amounts, timing, money passed on within 3 days).
- **Graph features** use its connections: distinct partners, reciprocity, PageRank, neighbours' traits, small money loops, bursts of fan-out and fan-in.
- Models are tested with accounts of the same ring held out together, so every ring is new to the model.
- Flagged accounts that trade with each other are grouped into suspected rings.

## Known limits (say these in the talk)
- Amounts are not converted between currencies (yen and dollars are mixed).
- The "money passed on within 3 days, similar amount" feature is an assumption to check on the real data.
- Labels spread through chains of payments, so some laundering accounts are not part of any listed pattern.
- This is simulated data: results show the method works on a realistic benchmark, not on real banks.
