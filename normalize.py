"""
Part-string normalization.
Ported from stock/digikey.py — kept identical so Step 1/2/3 all agree on the
same search term for a given input row.
"""

import re


def parse_part(particulars: str) -> dict:
    """
    Public entry point shared by all three pipeline steps.
    Returns {mpn, brand, full_material}, where `mpn` is the raw
    Particulars string used as-is for search/lookup.
    """
    particulars = re.sub(r"_x000D_", "", str(particulars)).strip()

    return {
        "mpn": particulars or None,
        "brand": "UNKNOWN",
        "full_material": particulars,
    }
