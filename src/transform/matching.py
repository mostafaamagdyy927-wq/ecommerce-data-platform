"""Product identity for comparing the same product across two stores.

B.TECH and Jumia both sell electronics in Egypt, but they name the same product
differently:

    B.TECH  Samsung Galaxy A17 , 256 GB , 8 GB , 4G LTE , Dual-SIM - Light Blue
    Jumia   Samsung Galaxy A17 - 6.7" 128GB/6GB Dual SIM 4G Mobile Phone - Black

There is no shared product id, so the match is heuristic: brand + model code.
The variant (storage / memory) is kept separate on purpose, because those two
rows above are *different variants* of one phone. Comparing them would claim a
price difference that does not exist, so `variants_compatible` blocks that pair.

The rules are conservative on purpose: a wrong match is worse than a missing
one. Recall is reported honestly in the dashboard instead of being faked.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# Brands worth recognising. Only these can produce a match key: a product whose
# brand we cannot name is left unmatched instead of being guessed.
BRANDS = frozenset(
    """
    apple samsung xiaomi redmi poco lenovo hp dell asus acer toshiba lg sony
    huawei honor oppo realme vivo infinix tecno nokia motorola oneplus google
    canon epson brother xerox jbl anker logitech microsoft braun philips beko
    fresh tornado midea ariston zanussi unionaire carrier sharp panasonic
    hisense tcl sandisk kingston transcend tp-link d-link redragon razer
    nintendo playstation xbox hikvision dahua blisbond recci baseus ugreen
    """.split()
)

# A listing that is an accessory for another product ("case for Samsung A17",
# "ANker R50i Shockproof Earphone Case Cover") must never be matched to the
# product it is made for. One false positive here claims a 90% saving that does
# not exist, so the rule is generous.
ACCESSORY_WORDS = (
    "case for",
    "cover for",
    "compatible with",
    "compatible for",
    "screen protector",
    "tempered glass",
    "protective case",
    "protective cover",
    "replacement part",
    "spare part",
    "charger for",
    "cable for",
)
ACCESSORY_TOKENS = frozenset({"case", "cases", "cover", "covers", "protector", "casing"})

# "256GB" / "8GB" / "512MB" describe the variant, not the model.
CAPACITY = re.compile(r"^\d+(gb|tb|mb)$")
YEAR = re.compile(r"^(19|20)\d\d$")
PLAIN_NUMBER = re.compile(r"^\d+(\.\d+)?$")
# Network / connectivity words that look like model codes.
NOT_A_MODEL = frozenset({"2g", "3g", "4g", "5g", "lte", "wifi", "usb", "bt"})
TOKEN = re.compile(r"^[a-z][a-z0-9.+-]*$|^\d+[a-z][a-z0-9.+-]*$")


def normalize(text: str | None) -> list[str]:
    """Lowercase, drop punctuation, split into tokens."""
    if not text:
        return []
    return re.sub(r"[^a-z0-9.]+", " ", str(text).lower()).split()


def is_accessory(title: str | None) -> bool:
    lowered = (title or "").lower()
    if any(word in lowered for word in ACCESSORY_WORDS):
        return True
    return any(token in ACCESSORY_TOKENS for token in normalize(title))


def extract_brand(title: str | None, given: str | None = None) -> str | None:
    """The brand of a product: the source's own brand column when it is a real
    brand, otherwise the first known brand word in the title."""
    if given:
        candidate = str(given).strip().lower()
        if candidate in BRANDS:
            return candidate
    for token in normalize(title):
        if token in BRANDS:
            return token
    return None


def extract_model(title: str | None) -> str | None:
    """The first code-like token of a title: 'A17', 'D1601B', 'M4', 'X5C'.

    Capacity ('256GB'), years ('2024'), plain numbers and decimal screen sizes
    ('6.7') are skipped: they describe the variant or the size, not the model.
    """
    for token in normalize(title):
        if not any(char.isdigit() for char in token):
            continue
        if token in NOT_A_MODEL:
            continue
        if CAPACITY.match(token) or YEAR.match(token) or PLAIN_NUMBER.match(token):
            continue
        if not TOKEN.match(token):
            continue
        return token
    return None


def extract_variant(title: str | None) -> list[str]:
    """Storage / memory tokens, sorted: ['128gb', '4gb'].

    Stores write the same variant many ways: "256 GB", "256GB/8GB",
    "256G/8GB", "8ram / 256 GB", "6 RAM", "4g-ram-64gb". Each is turned into
    "<number>gb" first, so they all read the same way.
    """
    if not title:
        return []
    text = str(title).lower()
    # "256G/8GB" -> "256GB/8GB" (only 2-4 digits followed by a slash, so "4G" the network is untouched)
    text = re.sub(r"(\d{2,4})\s*g(?=\s*/)", r"\1gb", text)
    # "8ram", "6 RAM", "4g-ram" -> "8gb", "6gb", "4gb" (not after a letter, so "A07 Ram" is safe)
    text = re.sub(r"(?<![a-z\d.])(\d+)\s*g?b?[\s-]*ram\b", r" \1gb ", text)
    # "128GB/6GB" and "128gb4gb" both become " 128gb 6gb "
    joined = re.sub(r"(\d+)\s*(gb|tb|mb)", r" \1\2 ", text)
    return sorted({token for token in normalize(joined) if CAPACITY.match(token)})
    """Storage / memory tokens, sorted: ['128gb', '4gb'].

    B.TECH writes "256 GB", Jumia writes "128GB/6GB"; joining a number to its
    unit first makes both read the same way.
    """
    if not title:
        return []
    # "128GB/6GB" and "128gb4gb" both become " 128gb 6gb " / " 128gb 4gb "
    joined = re.sub(r"(\d+)\s*(gb|tb|mb)", r" \1\2 ", str(title).lower())
    return sorted({token for token in normalize(joined) if CAPACITY.match(token)})


def variants_compatible(left, right) -> bool:
    """Two variants are comparable when they are equal, or when at least one
    listing does not state a variant at all (then we cannot tell them apart)."""
    left_set = set(left or ())
    right_set = set(right or ())
    if not left_set or not right_set:
        return True
    return left_set == right_set


@dataclass(frozen=True)
class MatchKey:
    """What the warehouse needs to know to compare two listings."""

    match_key: str | None
    brand: str | None
    model: str | None
    variant: list[str] = field(default_factory=list)
    is_accessory: bool = False

    @property
    def matched(self) -> bool:
        return self.match_key is not None


def build_match_key(title: str | None, brand: str | None = None) -> MatchKey:
    """brand + model, e.g. 'samsung|a17'. Accessories never get a key."""
    accessory = is_accessory(title)
    brand_key = extract_brand(title, brand)
    model_key = extract_model(title)
    key = None
    if not accessory and brand_key and model_key:
        key = f"{brand_key}|{model_key}"
    return MatchKey(
        match_key=key,
        brand=brand_key,
        model=model_key,
        variant=extract_variant(title),
        is_accessory=accessory,
    )

