import re
from pathlib import Path
import pandas as pd
from sklearn.model_selection import StratifiedGroupKFold

# ==========================================
# CONFIGURATION
# ==========================================
RAW_DATA_PATH = "data/olist_order_reviews_dataset.csv"
CLEANED_DATA_PATH = "data/olist_reviews_cleaned.csv"
SPLITS_DIR = Path("data/splits")

AGREEMENT_THRESHOLD = 0.80
RANDOM_STATE = 42

LABEL_MAP = {"Negative": 0, "Neutral": 1, "Positive": 2}
LABEL_NAMES = {0: "Negative", 1: "Neutral", 2: "Positive"}


# ==========================================
# HELPER FUNCTIONS
# ==========================================
def get_sentiment(score: int) -> str:
    if score <= 2:
        return "Negative"
    elif score == 3:
        return "Neutral"
    return "Positive"


def normalize_text(text: str) -> str:
    text = str(text).lower().strip()
    return re.sub(r"\s+", " ", text)


def is_low_information(text: str) -> bool:
    letters = re.findall(r"[a-zA-ZÀ-ÿ]", text)
    return len(letters) <= 1


# ==========================================
# STEP 1: CLEANING & CONFLICT RESOLUTION
# ==========================================
def clean_and_resolve_conflicts(input_path: str, output_path: str) -> pd.DataFrame:
    print("=" * 60)
    print("STEP 1: DATA CLEANING & CONFLICT RESOLUTION")
    print("=" * 60)

    df = pd.read_csv(input_path)
    print(f"Initial raw rows: {len(df)}")

    # 1. Keep non-empty written reviews & drop duplicate IDs
    df["review_comment_message"] = (
        df["review_comment_message"].fillna("").astype(str).str.strip()
    )
    df = df[df["review_comment_message"].str.len() > 0].copy()
    df = df.drop_duplicates(subset=["review_id"], keep="first").copy()

    # 2. Map ratings & normalize text
    df["original_sentiment"] = df["review_score"].apply(get_sentiment)
    df["normalized_text"] = df["review_comment_message"].apply(normalize_text)

    # 3. Remove low-information reviews (e.g. single letters, symbols only)
    df = df[~df["normalized_text"].apply(is_low_information)].copy()

    # 4. Group by normalized text and calculate sentiment agreement
    labels = ["Negative", "Neutral", "Positive"]
    pivot = pd.crosstab(df["normalized_text"], df["original_sentiment"]).reindex(
        columns=labels, fill_value=0
    )

    pivot["total_rows"] = pivot[labels].sum(axis=1)
    pivot["majority_count"] = pivot[labels].max(axis=1)
    pivot["majority_agreement"] = pivot["majority_count"] / pivot["total_rows"]
    pivot["final_sentiment"] = pivot[labels].idxmax(axis=1)

    # Keep groups meeting the agreement threshold
    accepted_groups = pivot[pivot["majority_agreement"] >= AGREEMENT_THRESHOLD].copy()
    df = df[df["normalized_text"].isin(accepted_groups.index)].copy()

    # 5. Assign unified group sentiment and numeric labels
    df["sentiment"] = df["normalized_text"].map(accepted_groups["final_sentiment"])
    df["label"] = df["sentiment"].map(LABEL_MAP)

    final_df = pd.DataFrame(
        {
            "review_id": df["review_id"].astype(str),
            "text": df["review_comment_message"].astype(str),
            "normalized_text": df["normalized_text"].astype(str),
            "review_comment_title": df["review_comment_title"].fillna("").astype(str),
            "sentiment": df["sentiment"],
            "label": df["label"].astype(int),
        }
    )

    # Save cleaned dataset
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    final_df.to_csv(output_path, index=False, encoding="utf-8-sig")

    print(f"Cleaned rows retained: {len(final_df)}")
    print(f"Unique text groups: {final_df['normalized_text'].nunique()}")
    print("\nSentiment Distribution (%):")
    print((final_df["sentiment"].value_counts(normalize=True) * 100).round(2))
    print(f"\nSaved cleaned dataset to: {output_path}\n")

    return final_df


# ==========================================
# STEP 2: GROUP-AWARE DATA SPLITTING
# ==========================================
def print_split_report(name: str, data: pd.DataFrame, total_len: int):
    print("-" * 50)
    print(f"{name} (Rows: {len(data)} | {round(len(data) / total_len * 100, 2)}%)")
    print("-" * 50)
    counts = data["label"].value_counts().reindex([0, 1, 2], fill_value=0)
    report = pd.DataFrame(
        {
            "Sentiment": [LABEL_NAMES[i] for i in counts.index],
            "Count": counts.values,
            "Percentage": (counts / len(data) * 100).values.round(2),
        }
    )
    print(report.to_string(index=False))
    print()


def split_dataset(df: pd.DataFrame, output_dir: Path):
    print("=" * 60)
    print("STEP 2: GROUP-AWARE SPLITTING (80% TRAIN / 10% VAL / 10% TEST)")
    print("=" * 60)

    # First Split: 90% Temp / 10% Test
    first_splitter = StratifiedGroupKFold(
        n_splits=10, shuffle=True, random_state=RANDOM_STATE
    )
    temp_idx, test_idx = next(
        first_splitter.split(df["text"], df["label"], df["normalized_text"])
    )
    temp_df = df.iloc[temp_idx].copy()
    test_df = df.iloc[test_idx].copy()

    # Second Split: 80% Train / 10% Validation (8/9 of 90% = 80%)
    second_splitter = StratifiedGroupKFold(
        n_splits=9, shuffle=True, random_state=RANDOM_STATE
    )
    train_idx, val_idx = next(
        second_splitter.split(
            temp_df["text"], temp_df["label"], temp_df["normalized_text"]
        )
    )
    train_df = temp_df.iloc[train_idx].copy()
    val_df = temp_df.iloc[val_idx].copy()

    # Verify Zero Data Leakage
    train_g = set(train_df["normalized_text"])
    val_g = set(val_df["normalized_text"])
    test_g = set(test_df["normalized_text"])

    assert not (train_g & val_g), "Data leakage between Train and Validation!"
    assert not (train_g & test_g), "Data leakage between Train and Test!"
    assert not (val_g & test_g), "Data leakage between Validation and Test!"
    print("Leakage Check: PASSED (0 overlapping text groups)\n")

    # Print Reports
    total_len = len(df)
    print_split_report("TRAIN SET", train_df, total_len)
    print_split_report("VALIDATION SET", val_df, total_len)
    print_split_report("TEST SET", test_df, total_len)

    # Save Splits
    output_dir.mkdir(parents=True, exist_ok=True)
    train_df.to_csv(output_dir / "train.csv", index=False, encoding="utf-8-sig")
    val_df.to_csv(output_dir / "validation.csv", index=False, encoding="utf-8-sig")
    test_df.to_csv(output_dir / "test.csv", index=False, encoding="utf-8-sig")

    print("=" * 60)
    print(f"All splits saved successfully to: {output_dir}/")
    print("=" * 60)


# ==========================================
# MAIN EXECUTION
# ==========================================
if __name__ == "__main__":
    cleaned_df = clean_and_resolve_conflicts(RAW_DATA_PATH, CLEANED_DATA_PATH)
    split_dataset(cleaned_df, SPLITS_DIR)