from pathlib import Path
from collections import Counter
from torchvision.datasets import ImageFolder

DATASET_PATH = Path("dataset_new")

for split in ["train", "val", "test"]:
    folder = DATASET_PATH / split

    print(f"\n{'=' * 45}")
    print(f"DATASET: {split.upper()}")
    print("=" * 45)

    if not folder.exists():
        print(f"Chua co thu muc: {folder}")
        continue

    dataset = ImageFolder(str(folder))

    print("Class mapping:", dataset.class_to_idx)
    print("Total images:", len(dataset))

    counts = Counter(dataset.targets)

    for class_name, class_id in dataset.class_to_idx.items():
        print(f"{class_name:<15}: {counts[class_id]} images")

        samples = [
            path for path, label in dataset.samples
            if label == class_id
        ]

        for path in samples[:2]:
            print("    Sample:", path)