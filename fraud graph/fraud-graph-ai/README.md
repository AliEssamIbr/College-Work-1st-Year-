# Fraud Ring Detection (Fraud Graph AI)

AI that catches fraud **and its connections**. It flags suspicious accounts, then groups the ones
that are linked (shared devices, money moving in loops) into suspected **fraud rings**, and draws
the ring as a network.

## How it works
1. **Graph**: accounts are nodes. Edges are money transfers and shared devices.
2. **Features**: for every account we compute normal behaviour features (age, amounts) and
   graph features (shared devices, money loops, clustering, PageRank, what its neighbours look like).
3. **Model**: a classifier scores every account. Rings are held out of training in each fold,
   so it is always tested on rings it has never seen.
4. **Rings**: flagged accounts that are connected to each other are grouped into suspected rings.
5. **App**: Streamlit demo with a ring table, interactive network view and per-account explanations.

## Data
There is no public dataset with labeled fraud rings, so `generate_data.py` builds a synthetic one with
hard cases: busy business accounts, households and public devices that share devices innocently,
rings that hide their devices, and camouflage transfers. Because we planted the rings, we can measure
how many the AI actually finds.

## Setup and run
```
pip install -r requirements.txt
python generate_data.py      # creates data/
python detect_rings.py       # trains, finds rings, creates results/ (about 30 seconds)
streamlit run app.py
```
`results/metrics.txt` holds all the numbers for the slides.

## IBM AML benchmark
`ibm/` runs the same idea on IBM's simulated anti-money-laundering dataset (laundering rings of several
pattern types, millions of transactions). See `ibm/README.md`. The app can show its results:
choose **IBM benchmark** in the sidebar and point it at the results folder.

## Files
- `ibm/`: pipeline for the IBM AML dataset
- `generate_data.py`: synthetic accounts, devices and transfers with planted fraud rings
- `graph_utils.py`: graph building, features, ring finding, explanations
- `detect_rings.py`: training, evaluation, ring detection
- `app.py`: Streamlit demo
- `ibm_view.py`: the app's IBM benchmark pages
- `legacy/`: the earlier single-transaction credit card model (kept as a baseline reference)

## Team roles
- Model: `detect_rings.py`, `graph_utils.py`
- App: `app.py`
- Presentation: slides and demo script

## Roadmap
- [x] Synthetic data with planted rings
- [x] Graph features + baseline-vs-graph comparison
- [x] Ring detection and network visualization
- [ ] Graph neural network (GraphSAGE) compared against the feature-based model
- [ ] Test on a real graph dataset (Elliptic Bitcoin)
- [ ] Live transaction stream demo and polished pitch
