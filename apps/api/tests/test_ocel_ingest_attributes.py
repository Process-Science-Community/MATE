"""OCEL 2.0 object attribute values (kept by pm4py in object_changes) reach the objects table."""

from __future__ import annotations

import pandas as pd

from mate.api.ingest.ocel import _with_initial_attribute_values

COLS = {"object_id": "ocel:oid", "object_type": "ocel:type"}


def test_earliest_change_fills_empty_attribute_columns() -> None:
    objects = pd.DataFrame(
        {
            "ocel:oid": ["p1", "p2", "c1"],
            "ocel:type": ["product", "product", "customer"],
            "price": [None, 5.0, None],
        }
    )
    ts = pd.to_datetime(["1970-01-01", "2024-02-01", "1970-01-01", "1970-01-01"], utc=True)
    changes = pd.DataFrame(
        {
            "ocel:oid": ["p1", "p1", "p2", "c1"],
            "ocel:type": ["product", "product", "product", "customer"],
            "ocel:timestamp": ts,
            "ocel:field": ["price", "price", "price", "role"],
            "price": [10.0, 12.0, 7.0, None],
            "role": [None, None, None, "vip"],
        }
    ).iloc[[1, 0, 2, 3]]  # out of time order on purpose

    out = _with_initial_attribute_values(objects, changes, COLS)

    assert out["price"].tolist()[:2] == [10.0, 5.0]  # earliest value; an existing value wins
    assert out["role"].isna().tolist() == [True, True, False] and out["role"].iloc[2] == "vip"
    assert _with_initial_attribute_values(objects, pd.DataFrame(), COLS) is objects
