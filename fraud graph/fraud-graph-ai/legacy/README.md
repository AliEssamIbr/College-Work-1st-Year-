# Legacy: credit card baseline

The first version of the project: a per-transaction fraud classifier on the Kaggle
"Credit Card Fraud Detection" dataset (creditcard.csv, not included).
It looks at each transaction alone, with no connections between accounts, so it cannot find fraud rings.
Kept as a baseline reference. Run from inside this folder: python train_model.py
