
import os
import json
import torch
import pandas as pd
import numpy as np

from pathlib import Path
from torch.utils.data import Dataset, DataLoader
from torch.optim import AdamW

from transformers import (
    AutoTokenizer,
    AutoModelForSequenceClassification,
    get_linear_schedule_with_warmup
)

from sklearn.utils.class_weight import compute_class_weight
from sklearn.metrics import (
    accuracy_score,
    precision_recall_fscore_support,
    classification_report,
    confusion_matrix
)

from tqdm import tqdm

# ==========================================
# 1. CONFIGURATION
# ==========================================

MODEL_NAME = "FacebookAI/xlm-roberta-base"

TRAIN_PATH = "data/splits/train.csv"
VAL_PATH = "data/splits/validation.csv"
TEST_PATH = "data/splits/test.csv"

MODEL_DIR = Path("models/xlm_roberta_sentiment")
METRICS_DIR = Path("outputs/metrics")

MAX_LENGTH = 128
BATCH_SIZE = 4
GRADIENT_ACCUMULATION = 4
EPOCHS = 3
LEARNING_RATE = 2e-5
RANDOM_STATE = 42

LABEL_NAMES = ["Negative", "Neutral", "Positive"]
NUM_LABELS = 3

# ==========================================
# 2. DEVICE
# ==========================================

torch.manual_seed(RANDOM_STATE)
np.random.seed(RANDOM_STATE)

DEVICE = torch.device(
    "cuda" if torch.cuda.is_available() else "cpu"
)

USE_FP16 = DEVICE.type == "cuda"

print("=" * 60)
print("SENTIMENT ANALYSIS - XLM-RoBERTa")
print("=" * 60)

print("Device:", DEVICE)

if USE_FP16:
    print("GPU:", torch.cuda.get_device_name(0))
    print(
        "GPU Memory:",
        round(torch.cuda.get_device_properties(0).total_memory / 1024**3, 2),
        "GB"
    )

# ==========================================
# 3. LOAD DATA
# ==========================================

def load_split(path):
    data = pd.read_csv(
        path,
        keep_default_na=False,
        dtype={
            "text": "string",
            "normalized_text": "string"
        }
    )

    data["label"] = pd.to_numeric(
        data["label"],
        errors="raise"
    ).astype(int)

    if data["text"].str.strip().eq("").any():
        raise ValueError(f"Empty text found in {path}")

    if not data["label"].isin([0, 1, 2]).all():
        raise ValueError(f"Invalid labels found in {path}")

    return data


train_df = load_split(TRAIN_PATH)
val_df = load_split(VAL_PATH)
test_df = load_split(TEST_PATH)

print("\nDataset sizes:")
print("Train:", len(train_df))
print("Validation:", len(val_df))
print("Test:", len(test_df))

# Check group leakage
train_groups = set(train_df["normalized_text"])
val_groups = set(val_df["normalized_text"])
test_groups = set(test_df["normalized_text"])

assert not (train_groups & val_groups), "Train/Val leakage!"
assert not (train_groups & test_groups), "Train/Test leakage!"
assert not (val_groups & test_groups), "Val/Test leakage!"

print("\nGroup leakage check: PASSED")

# ==========================================
# 4. CLASS WEIGHTS
# ==========================================

class_weights = compute_class_weight(
    class_weight="balanced",
    classes=np.array([0, 1, 2]),
    y=train_df["label"].values
)

class_weights = torch.tensor(
    class_weights,
    dtype=torch.float32,
    device=DEVICE
)

print("\nClass Weights:")
for name, weight in zip(LABEL_NAMES, class_weights):
    print(f"{name}: {weight.item():.4f}")

# ==========================================
# 5. TOKENIZER
# ==========================================

print("\nLoading tokenizer...")

tokenizer = AutoTokenizer.from_pretrained(MODEL_NAME)

# ==========================================
# 6. DATASET
# ==========================================

class ReviewDataset(Dataset):

    def __init__(self, dataframe):
        self.texts = dataframe["text"].tolist()
        self.labels = dataframe["label"].tolist()

        self.encodings = tokenizer(
            self.texts,
            truncation=True,
            padding="max_length",
            max_length=MAX_LENGTH,
            return_tensors="pt"
        )

    def __len__(self):
        return len(self.labels)

    def __getitem__(self, index):
        return {
            "input_ids": self.encodings["input_ids"][index],
            "attention_mask": self.encodings["attention_mask"][index],
            "labels": torch.tensor(
                self.labels[index],
                dtype=torch.long
            )
        }


print("\nTokenizing datasets...")

train_dataset = ReviewDataset(train_df)
val_dataset = ReviewDataset(val_df)
test_dataset = ReviewDataset(test_df)

train_loader = DataLoader(
    train_dataset,
    batch_size=BATCH_SIZE,
    shuffle=True,
    num_workers=0,
    pin_memory=USE_FP16,
    drop_last=True
)

val_loader = DataLoader(
    val_dataset,
    batch_size=BATCH_SIZE,
    shuffle=False,
    num_workers=0,
    pin_memory=USE_FP16
)

test_loader = DataLoader(
    test_dataset,
    batch_size=BATCH_SIZE,
    shuffle=False,
    num_workers=0,
    pin_memory=USE_FP16
)

# ==========================================
# 7. LOAD MODEL
# ==========================================

print("\nLoading XLM-RoBERTa model...")

model = AutoModelForSequenceClassification.from_pretrained(
    MODEL_NAME,
    num_labels=NUM_LABELS,
    id2label={
        0: "Negative",
        1: "Neutral",
        2: "Positive"
    },
    label2id={
        "Negative": 0,
        "Neutral": 1,
        "Positive": 2
    }
)

model.gradient_checkpointing_enable()
model.config.use_cache = False

model.to(DEVICE)

criterion = torch.nn.CrossEntropyLoss(
    weight=class_weights
)

optimizer = AdamW(
    model.parameters(),
    lr=LEARNING_RATE,
    weight_decay=0.01
)

# ==========================================
# 8. LEARNING RATE SCHEDULER
# ==========================================

updates_per_epoch = len(train_loader) // GRADIENT_ACCUMULATION
total_steps = updates_per_epoch * EPOCHS

scheduler = get_linear_schedule_with_warmup(
    optimizer,
    num_warmup_steps=int(total_steps * 0.1),
    num_training_steps=total_steps
)

scaler = torch.amp.GradScaler(
    "cuda",
    enabled=USE_FP16
)

# ==========================================
# 9. EVALUATION FUNCTION
# ==========================================

def evaluate(data_loader):

    model.eval()

    all_predictions = []
    all_labels = []
    total_loss = 0

    with torch.no_grad():

        for batch in data_loader:

            input_ids = batch["input_ids"].to(DEVICE)
            attention_mask = batch["attention_mask"].to(DEVICE)
            labels = batch["labels"].to(DEVICE)

            with torch.amp.autocast(
                device_type=DEVICE.type,
                dtype=torch.float16,
                enabled=USE_FP16
            ):
                outputs = model(
                    input_ids=input_ids,
                    attention_mask=attention_mask
                )

                loss = criterion(
                    outputs.logits.float(),
                    labels
                )

            total_loss += loss.item()

            predictions = torch.argmax(
                outputs.logits,
                dim=1
            )

            all_predictions.extend(
                predictions.cpu().numpy()
            )

            all_labels.extend(
                labels.cpu().numpy()
            )

    accuracy = accuracy_score(
        all_labels,
        all_predictions
    )

    precision, recall, f1, _ = precision_recall_fscore_support(
        all_labels,
        all_predictions,
        average="macro",
        zero_division=0
    )

    return {
        "loss": total_loss / len(data_loader),
        "accuracy": accuracy,
        "precision": precision,
        "recall": recall,
        "macro_f1": f1,
        "predictions": all_predictions,
        "labels": all_labels
    }


# ==========================================
# 10. TRAINING LOOP
# ==========================================

MODEL_DIR.mkdir(parents=True, exist_ok=True)
METRICS_DIR.mkdir(parents=True, exist_ok=True)

best_f1 = -1
history = []

print("\nStarting training...")

for epoch in range(EPOCHS):

    model.train()
    optimizer.zero_grad(set_to_none=True)

    total_train_loss = 0
    progress = tqdm(
        enumerate(train_loader),
        total=len(train_loader),
        desc=f"Epoch {epoch + 1}/{EPOCHS}"
    )

    for step, batch in progress:

        input_ids = batch["input_ids"].to(DEVICE)
        attention_mask = batch["attention_mask"].to(DEVICE)
        labels = batch["labels"].to(DEVICE)

        with torch.amp.autocast(
            device_type=DEVICE.type,
            dtype=torch.float16,
            enabled=USE_FP16
        ):
            outputs = model(
                input_ids=input_ids,
                attention_mask=attention_mask
            )

            loss = criterion(
                outputs.logits.float(),
                labels
            )

            loss = loss / GRADIENT_ACCUMULATION

        scaler.scale(loss).backward()

        total_train_loss += loss.item() * GRADIENT_ACCUMULATION

        if (step + 1) % GRADIENT_ACCUMULATION == 0:

            scaler.unscale_(optimizer)

            torch.nn.utils.clip_grad_norm_(
                model.parameters(),
                max_norm=1.0
            )

            scaler.step(optimizer)
            scaler.update()

            scheduler.step()
            optimizer.zero_grad(set_to_none=True)

        progress.set_postfix(
            loss=f"{loss.item() * GRADIENT_ACCUMULATION:.4f}"
        )

    train_loss = total_train_loss / len(train_loader)

    # Validation
    val_results = evaluate(val_loader)

    epoch_results = {
        "epoch": epoch + 1,
        "train_loss": train_loss,
        "val_loss": val_results["loss"],
        "val_accuracy": val_results["accuracy"],
        "val_precision": val_results["precision"],
        "val_recall": val_results["recall"],
        "val_macro_f1": val_results["macro_f1"]
    }

    history.append(epoch_results)

    print("\n" + "=" * 60)
    print(f"EPOCH {epoch + 1} RESULTS")
    print("=" * 60)

    for key, value in epoch_results.items():
        if key != "epoch":
            print(f"{key}: {value:.4f}")

    # Save best model
    if val_results["macro_f1"] > best_f1:

        best_f1 = val_results["macro_f1"]

        model.save_pretrained(MODEL_DIR)
        tokenizer.save_pretrained(MODEL_DIR)

        print("\nBest model saved!")

    if USE_FP16:
        torch.cuda.empty_cache()

# ==========================================
# 11. FINAL TEST
# ==========================================

print("\nLoading best model for final test...")

del model

model = AutoModelForSequenceClassification.from_pretrained(
    MODEL_DIR
).to(DEVICE)

model.eval()

test_results = evaluate(test_loader)

print("\n" + "=" * 60)
print("FINAL TEST RESULTS")
print("=" * 60)

print(f"Accuracy:  {test_results['accuracy']:.4f}")
print(f"Precision: {test_results['precision']:.4f}")
print(f"Recall:    {test_results['recall']:.4f}")
print(f"Macro F1:  {test_results['macro_f1']:.4f}")

print("\nClassification Report:")

print(
    classification_report(
        test_results["labels"],
        test_results["predictions"],
        labels=[0, 1, 2],
        target_names=LABEL_NAMES,
        zero_division=0
    )
)

print("\nConfusion Matrix:")

print(
    confusion_matrix(
        test_results["labels"],
        test_results["predictions"],
        labels=[0, 1, 2]
    )
)

# ==========================================
# 12. SAVE METRICS
# ==========================================

results = {
    "model": MODEL_NAME,
    "best_validation_macro_f1": float(best_f1),
    "test_accuracy": float(test_results["accuracy"]),
    "test_precision": float(test_results["precision"]),
    "test_recall": float(test_results["recall"]),
    "test_macro_f1": float(test_results["macro_f1"]),
    "history": history
}

with open(
    METRICS_DIR / "xlm_roberta_results.json",
    "w",
    encoding="utf-8"
) as file:
    json.dump(
        results,
        file,
        ensure_ascii=False,
        indent=4
    )

print("\nModel saved to:", MODEL_DIR)
print("Metrics saved to:", METRICS_DIR)
print("\nTraining completed successfully!")
