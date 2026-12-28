import torch
import torch.nn as nn
from torchvision import datasets, transforms
from torch.utils.data import DataLoader
import numpy as np


MODEL_PATH = 'models\\drowsiness_model.pth'
TEST_PATH = 'dataset_new\\test'
BATCH_SIZE = 32


# =========================
# MODEL
# =========================

class DrowsinessCNN(nn.Module):
    def __init__(self):
        super(DrowsinessCNN, self).__init__()

        self.conv1 = nn.Conv2d(3, 32, 3, padding=1)
        self.conv2 = nn.Conv2d(32, 64, 3, padding=1)
        self.conv3 = nn.Conv2d(64, 128, 3, padding=1)

        self.pool = nn.MaxPool2d(2, 2)
        self.relu = nn.ReLU()

        self.fc1 = nn.Linear(128 * 18 * 18, 512)
        self.dropout = nn.Dropout(0.5)
        self.fc2 = nn.Linear(512, 4)

    def forward(self, x):
        x = self.pool(self.relu(self.conv1(x)))
        x = self.pool(self.relu(self.conv2(x)))
        x = self.pool(self.relu(self.conv3(x)))

        x = x.view(-1, 128 * 18 * 18)

        x = self.relu(self.fc1(x))
        x = self.dropout(x)

        return self.fc2(x)


# =========================
# DEVICE
# =========================

device = torch.device(
    "cuda" if torch.cuda.is_available() else "cpu"
)

print("Device:", device)


# =========================
# LOAD MODEL
# =========================

print("Loading model...")

model = DrowsinessCNN().to(device)

model.load_state_dict(
    torch.load(
        MODEL_PATH,
        map_location=device
    )
)

model.eval()

print("Model loaded successfully!")


# =========================
# DATASET
# =========================

transform = transforms.Compose([
    transforms.Resize((145, 145)),
    transforms.ToTensor(),
    transforms.Normalize(
        (0.5, 0.5, 0.5),
        (0.5, 0.5, 0.5)
    )
])

test_data = datasets.ImageFolder(
    TEST_PATH,
    transform=transform
)

test_loader = DataLoader(
    test_data,
    batch_size=BATCH_SIZE,
    shuffle=False
)

print("\nClasses:")
print(test_data.classes)

print("Number of test images:", len(test_data))


# =========================
# PREDICT
# =========================

all_preds = []
all_labels = []

print("\nEvaluating...")

with torch.no_grad():

    for images, labels in test_loader:

        images = images.to(device)

        outputs = model(images)

        predictions = torch.argmax(
            outputs,
            dim=1
        )

        all_preds.extend(
            predictions.cpu().numpy()
        )

        all_labels.extend(
            labels.numpy()
        )


all_preds = np.array(all_preds)
all_labels = np.array(all_labels)


# =========================
# CONFUSION MATRIX
# =========================

num_classes = len(test_data.classes)

cm = np.zeros(
    (num_classes, num_classes),
    dtype=int
)

for actual, predicted in zip(
    all_labels,
    all_preds
):
    cm[actual][predicted] += 1


print("\n==============================")
print("CONFUSION MATRIX")
print("==============================")

print("Rows    = Actual")
print("Columns = Predicted\n")

print(
    f"{'':15}",
    end=""
)

for name in test_data.classes:
    print(
        f"{name:>15}",
        end=""
    )

print()

for i, name in enumerate(test_data.classes):

    print(
        f"{name:<15}",
        end=""
    )

    for j in range(num_classes):

        print(
            f"{cm[i][j]:>15}",
            end=""
        )

    print()


# =========================
# ACCURACY
# =========================

correct = np.trace(cm)
total = np.sum(cm)

accuracy = correct / total


print("\n==============================")
print("OVERALL RESULT")
print("==============================")

print(
    f"Correct : {correct}/{total}"
)

print(
    f"Accuracy: {accuracy:.4f}"
)

print(
    f"Accuracy: {accuracy * 100:.2f}%"
)


# =========================
# PRECISION / RECALL / F1
# =========================

print("\n==============================")
print("CLASSIFICATION REPORT")
print("==============================")

print(
    f"{'Class':<15}"
    f"{'Precision':>12}"
    f"{'Recall':>12}"
    f"{'F1':>12}"
    f"{'Support':>12}"
)

precisions = []
recalls = []
f1s = []

for i, name in enumerate(test_data.classes):

    tp = cm[i][i]

    fp = np.sum(cm[:, i]) - tp

    fn = np.sum(cm[i, :]) - tp

    support = np.sum(cm[i, :])

    precision = (
        tp / (tp + fp)
        if tp + fp > 0
        else 0
    )

    recall = (
        tp / (tp + fn)
        if tp + fn > 0
        else 0
    )

    f1 = (
        2 * precision * recall
        / (precision + recall)
        if precision + recall > 0
        else 0
    )

    precisions.append(precision)
    recalls.append(recall)
    f1s.append(f1)

    print(
        f"{name:<15}"
        f"{precision:>12.4f}"
        f"{recall:>12.4f}"
        f"{f1:>12.4f}"
        f"{support:>12}"
    )


print("\n------------------------------")

print(
    f"{'Macro Avg':<15}"
    f"{np.mean(precisions):>12.4f}"
    f"{np.mean(recalls):>12.4f}"
    f"{np.mean(f1s):>12.4f}"
)