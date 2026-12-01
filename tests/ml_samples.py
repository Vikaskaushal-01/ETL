"""Synthetic sales data for the repair-model tests: a clean generator and a messy file with known errors."""
import random
from datetime import datetime, timedelta

import pandas as pd

CITIES = ["Delhi", "Mumbai", "Chennai", "Kolkata", "Bengaluru", "Hyderabad"]
COUNTRIES = ["India", "United States", "United Kingdom", "Germany"]
PRODUCTS = {f"P{n:03d}": round(5 + n * 7.25, 2) for n in range(1, 13)}  # each product has one unit price
STATUSES = ["Paid", "Shipped", "Refunded"]
STATUS_TYPOS = {"Paid": "Paaid", "Shipped": "Shiped", "Refunded": "Refundd"}


def clean_sales(n: int = 400, seed: int = 1, start_id: int = 1) -> pd.DataFrame:
    rng = random.Random(seed)
    base = datetime(2025, 1, 1)
    rows = []
    for k in range(n):
        product = rng.choice(list(PRODUCTS))
        qty = rng.randint(1, 9)
        price = PRODUCTS[product]
        rows.append({
            "sale_id": f"S{start_id + k:05d}",
            "order_id": f"ORD-{rng.randint(1, 60):04d}",
            "product_id": product,
            "quantity": qty,
            "unit_price": price,
            "total_price": round(qty * price, 2),
            "sale_date": (base + timedelta(days=rng.randint(0, 300))).strftime("%Y-%m-%d %H:%M:%S"),
            "city": rng.choice(CITIES),
            "country": rng.choice(COUNTRIES),
            "status": rng.choice(STATUSES),
        })
    return pd.DataFrame(rows)


def messy_sales(seed: int = 2) -> tuple:
    """(messy DataFrame, expected fixes {(row_index, column): true value}) built from clean rows."""
    clean = clean_sales(240, seed=seed, start_id=5001)
    messy = clean.copy().astype(object)
    truth = {}

    def put(i, col, bad):
        truth[(i, col)] = clean.at[i, col]
        messy.at[i, col] = bad

    put(3, "city", "Dehli") if clean.at[3, "city"] == "Delhi" else put(3, "city", clean.at[3, "city"].upper() + " ")
    put(5, "country", "Untied States") if clean.at[5, "country"] == "United States" else put(5, "country", clean.at[5, "country"] + "  ")
    put(7, "city", "DELHI ") if clean.at[7, "city"] == "Delhi" else put(7, "city", clean.at[7, "city"].lower())
    put(9, "unit_price", f"${clean.at[9, 'unit_price']:,.2f}")
    put(11, "total_price", f"{clean.at[11, 'total_price']:,.2f} USD")
    put(13, "sale_date", datetime.strptime(clean.at[13, "sale_date"], "%Y-%m-%d %H:%M:%S").strftime("%d %b %Y"))
    put(15, "sale_date", datetime.strptime(clean.at[15, "sale_date"], "%Y-%m-%d %H:%M:%S").strftime("%B %d, %Y"))
    put(17, "unit_price", None)                                       # predicted from product_id
    put(19, "quantity", None)                                         # derived: total / unit_price
    put(21, "total_price", None)                                      # derived: quantity * unit_price
    put(23, "quantity", -int(clean.at[23, "quantity"]))               # impossible negative
    put(25, "unit_price", clean.at[25, "unit_price"] * 1000)          # outlier
    put(27, "total_price", round(clean.at[27, "total_price"] + 500, 2))  # breaks total = quantity * unit_price
    put(29, "status", STATUS_TYPOS[clean.at[29, "status"]])
    put(31, "quantity", "abc")                                         # not a number
    messy.at[33, "sale_id"] = None                                     # missing primary key
    messy.at[35, "sale_id"] = messy.at[34, "sale_id"]                  # duplicate key, different row
    messy.at[37, "order_id"] = "0RD-" + str(messy.at[37, "order_id"])[4:]   # orphan FK with a typo
    messy.at[39, "order_id"] = "ORD-9999"                              # orphan FK, no close parent
    # a row whose values are shifted left by one from product_id (a missing field)
    shifted = list(messy.loc[41])
    j = list(messy.columns).index("product_id")
    for col in ["product_id"]:
        truth[(41, col)] = clean.at[41, col]
    messy.loc[41] = shifted[:j] + shifted[j + 1:] + [None]
    messy.loc[len(messy)] = [None] * len(messy.columns)                # completely empty: unrecoverable
    return messy, truth


if __name__ == "__main__":  # writes the sample files used by the docs
    import os
    here = os.path.join(os.path.dirname(__file__), "data")
    os.makedirs(here, exist_ok=True)
    clean_sales().to_csv(os.path.join(here, "clean_sales.csv"), index=False)
    messy_sales()[0].to_csv(os.path.join(here, "messy_sales.csv"), index=False)
    print("written", here)
