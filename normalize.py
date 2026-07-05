"""
Part-string classification and MPN/brand extraction.
Ported from stock/digikey.py — kept identical so Step 1/2/3 all agree on the
same search term for a given input row.
"""

import re

# Strings that start with these are generic passive descriptions.
# They have no discrete MPN and cannot be looked up by part number.
_PASSIVE_PREFIXES = (
    "CHIP RESISTOR",
    "CER DISC",
    "NTC ",
    "JWCO_",
    "X2 ",
    "X2-",
    "CBB",
)

# These tokens are category labels prepended before the actual MPN.
_STRIP_PREFIXES = {
    "TR",
    "TRIMPOT",
    "DIODE",
    "MOSFET",
    "MOV",
    "OPTO",
    "RELAY",
    "TMOV",
    "IC",
}


def is_valid_mpn(mpn: str) -> bool:
    """
    Returns False if the extracted MPN looks like a generic English word
    rather than a real part number.

    Valid MPNs contain at least one digit or a special character
    (hyphen, slash, dot, plus, parenthesis). Pure alphabetic strings
    of 4+ characters are category labels or descriptive words.
    Short tokens of 3 chars or fewer (e.g. 'ON', 'ST', 'TI') are
    allowed because they can be legitimate single-part entries.
    """
    if not mpn:
        return False
    if len(mpn) <= 3:
        return True
    if re.search(r"\d", mpn):
        return True
    if re.search(r"[-/\.\+\(\)]", mpn):
        return True
    return False


def classify_part(particulars: str) -> str:
    """
    Returns one of:
      'passive_generic'  - generic passive description, no searchable MPN
      'prefixed'         - category label (TR/IC/DIODE/…) before the MPN
      'datecoded'        - first token has fused lot/date code (e.g. 74HC02D,653)
      'standard'         - first token is the clean MPN
    """
    p_upper = particulars.strip().upper()

    for prefix in _PASSIVE_PREFIXES:
        if p_upper.startswith(prefix.upper()):
            return "passive_generic"

    tokens = particulars.split()
    if tokens and tokens[0].upper() in _STRIP_PREFIXES:
        return "prefixed"

    first = tokens[0] if tokens else ""
    if re.search(r",\d{3,}", first):
        return "datecoded"

    return "standard"


def extract_mpn(particulars: str, part_type: str):
    """
    Returns the clean MPN to use as the search term,
    or None when there is no searchable MPN (passive_generic).
    """
    if part_type == "passive_generic":
        return None

    tokens = particulars.split()

    if part_type == "prefixed":
        return tokens[1] if len(tokens) > 1 else None

    if part_type == "datecoded":
        return re.sub(r",\d{3,}.*$", "", tokens[0])

    return tokens[0] if tokens else None


def extract_brand(particulars: str, part_type: str) -> str:
    """
    Returns the brand/manufacturer token from the Particulars string.
    """
    tokens = particulars.split()
    if not tokens:
        return "UNKNOWN"

    if part_type == "prefixed" and len(tokens) <= 2:
        return "UNKNOWN"

    if len(tokens) == 1:
        return "UNKNOWN"

    last = tokens[-1]

    if re.match(r"^\([\d\.\*/]+\)$", last) or not re.search(r"[A-Za-z]", last):
        tokens = tokens[:-1]
        if not tokens:
            return "UNKNOWN"
        last = tokens[-1]
        if part_type == "prefixed" and len(tokens) <= 1:
            return "UNKNOWN"

    if "=" in last:
        last = last.rsplit("-", 1)[-1]

    return last


def parse_part(particulars: str) -> dict:
    """
    Public entry point shared by all three pipeline steps.
    Returns {mpn, brand, part_type, full_material}.
    """
    particulars = re.sub(r"_x000D_", "", str(particulars)).strip()
    part_type = classify_part(particulars)
    mpn = extract_mpn(particulars, part_type)
    brand = extract_brand(particulars, part_type)

    if mpn is not None and not is_valid_mpn(mpn):
        mpn = None

    return {
        "mpn": mpn,
        "brand": brand,
        "part_type": part_type,
        "full_material": particulars,
    }
