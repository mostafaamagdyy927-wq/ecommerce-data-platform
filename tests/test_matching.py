"""Unit tests for the cross-store matching rules (no database needed)."""

from transform.matching import (
    build_match_key,
    extract_brand,
    extract_model,
    extract_variant,
    is_accessory,
    variants_compatible,
)

BTECH_A17 = "Samsung Galaxy A17 , 256 GB , 8 GB , 4G LTE , Dual-SIM - Light Blue"
JUMIA_A17 = 'Samsung Galaxy A17 - 6.7" 128GB/6GB Dual SIM 4G Mobile Phone - Black'
BTECH_X5C = "Honor X5C Plus , 128 GB , 4 GB - Ocean Cyan"
JUMIA_X5C = "Honor X5c Plus Dual SIM 4G 128GB/4GB - Ocean Cyan"


def test_brand_from_title_and_from_column():
    assert extract_brand("Lenovo IdeaPad Slim 3i Laptop") == "lenovo"
    assert extract_brand("Whatever title", "SAMSUNG") == "samsung"


def test_junk_brand_column_is_ignored():
    # Jumia's scraper sometimes writes a word from the title into the brand column.
    assert extract_brand("Generic silicone case", "Case") is None
    assert extract_brand("Silicone Case for Samsung A17", "Silicone") == "samsung"


def test_model_skips_capacity_years_and_screen_sizes():
    assert extract_model(BTECH_A17) == "a17"
    assert extract_model("Philips Cordless Telephone ,Black - D1601B/63") == "d1601b"
    assert extract_model("Lenovo IdeaPad 15.6 inch 256GB 2024") is None


def test_network_words_are_not_models():
    assert extract_model("4G LTE Mobile Phone 256 GB") is None


def test_variant_reads_both_writing_styles():
    assert extract_variant(BTECH_A17) == ["256gb", "8gb"]
    assert extract_variant(JUMIA_A17) == ["128gb", "6gb"]


def test_accessories_never_get_a_match_key():
    key = build_match_key("Compatible case for Anker Soundcore P41i headphones")
    assert key.is_accessory is True
    assert key.match_key is None


def test_same_phone_same_key():
    left = build_match_key(BTECH_A17)
    right = build_match_key(JUMIA_A17, "Samsung")
    assert left.match_key == right.match_key == "samsung|a17"


def test_two_variants_of_one_phone_are_not_comparable():
    left = build_match_key(BTECH_A17)
    right = build_match_key(JUMIA_A17, "Samsung")
    assert not variants_compatible(left.variant, right.variant)


def test_same_variant_is_comparable():
    left = build_match_key(BTECH_X5C)
    right = build_match_key(JUMIA_X5C, "Honor")
    assert left.match_key == right.match_key == "honor|x5c"
    assert variants_compatible(left.variant, right.variant)


def test_missing_variant_on_one_side_still_compares():
    left = build_match_key("Philips Cordless Telephone ,Black - D1601B/63")
    right = build_match_key("Philips Wireless Telephone - Black D1601B-63", "Philips")
    assert variants_compatible(left.variant, right.variant)


def test_accessory_detection_words():
    assert is_accessory("Protective cover for iPhone 15")
    assert not is_accessory("Apple iPhone 15 128GB")


def test_variant_written_in_different_ways_reads_the_same():
    expected = ["256gb", "8gb"]
    assert extract_variant("Galaxy A17 Dual SIM 4G 256G/8GB - Grey") == expected
    assert extract_variant("Galaxy A17- 6.7-inch 8ram / 256 GB ,50mp") == expected
    assert extract_variant("Galaxy A07 6 RAM ,128GB Black.") == ["128gb", "6gb"]
    assert extract_variant("oppo-a6x-dual-sim-4g-ice-blue-4g-ram-64gb") == ["4gb", "64gb"]


def test_model_name_is_not_read_as_ram():
    # "A07 Ram 6" must not turn the model code A07 into "07gb".
    assert "07gb" not in extract_variant("Samsung A07 Ram 6 / 128 Black")