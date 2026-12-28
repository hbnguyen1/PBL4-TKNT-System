import cv2
import torch
import torch.nn as nn
import mediapipe as mp
import time

# ============================================================
# CONFIG
# ============================================================
MODEL_PATH = "models/drowsiness_model.pth"
IMAGE_SIZE = (145, 145)
LABELS = ["Closed", "Open", "no_yawn", "yawn"]

# ============================================================
# EYE STATE
# ============================================================
CLOSED_THRESHOLD = 10
closed_frames = 0

# ============================================================
# MOUTH STATE
# ============================================================
MAR_HIGH_THRESHOLD = 0.50
MAR_LOW_THRESHOLD = 0.40
YAWN_START_THRESHOLD = 10
PROLONGED_MOUTH_THRESHOLD = 30
mouth_open_frames = 0

# ============================================================
# YAWN EVENT
# ============================================================
YAWN_DISPLAY_FRAMES = 40
recent_yawn_frames = 0

# ============================================================
# DRIVER STATE
# ============================================================
driver_state = "ACTIVE"

# ============================================================
# CNN MODEL
# ============================================================
class DrowsinessCNN(nn.Module):
    def __init__(self):
        super(DrowsinessCNN, self).__init__()
        self.conv1 = nn.Conv2d(3, 32, kernel_size=3, padding=1)
        self.conv2 = nn.Conv2d(32, 64, kernel_size=3, padding=1)
        self.conv3 = nn.Conv2d(64, 128, kernel_size=3, padding=1)
        self.pool = nn.MaxPool2d(2, 2)
        self.relu = nn.ReLU()
        self.fc1 = nn.Linear(128 * 18 * 18, 512)
        self.dropout = nn.Dropout(0.5)
        self.fc2 = nn.Linear(512, 4)

    def forward(self, x):
        x = self.relu(self.conv1(x))
        x = self.pool(x)
        x = self.relu(self.conv2(x))
        x = self.pool(x)
        x = self.relu(self.conv3(x))
        x = self.pool(x)
        x = x.view(x.size(0), -1)
        x = self.relu(self.fc1(x))
        x = self.dropout(x)
        x = self.fc2(x)
        return x

# ============================================================
# LOAD MODEL
# ============================================================
device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
print("Device:", device)

model = DrowsinessCNN()
model.load_state_dict(torch.load(MODEL_PATH, map_location=device))
model.to(device)
model.eval()

print("Model loaded successfully!")

# ============================================================
# MEDIAPIPE
# ============================================================
mp_face_mesh = mp.solutions.face_mesh
face_mesh = mp_face_mesh.FaceMesh(
    static_image_mode=False,
    max_num_faces=1,
    refine_landmarks=True,
    min_detection_confidence=0.5,
    min_tracking_confidence=0.5
)

# ============================================================
# EYE LANDMARKS
# ============================================================
LEFT_EYE = [33, 133, 159, 145, 160, 144]
RIGHT_EYE = [362, 263, 386, 374, 387, 373]

# ============================================================
# MOUTH LANDMARKS
# ============================================================
MOUTH_LEFT_INNER = 78
MOUTH_RIGHT_INNER = 308
MOUTH_TOP = 13
MOUTH_BOTTOM = 14
MOUTH_TOP_LEFT = 82
MOUTH_BOTTOM_LEFT = 87
MOUTH_TOP_RIGHT = 312
MOUTH_BOTTOM_RIGHT = 317

# ============================================================
# PREPROCESS
# ============================================================
def preprocess_eye(eye):
    eye = cv2.resize(eye, IMAGE_SIZE)
    eye = cv2.cvtColor(eye, cv2.COLOR_BGR2RGB)
    eye = eye.astype("float32") / 255.0
    eye = (eye - 0.5) / 0.5
    eye = eye.transpose(2, 0, 1)
    tensor = torch.from_numpy(eye).unsqueeze(0)
    tensor = tensor.to(device)
    return tensor

# ============================================================
# GET EYE ROI
# ============================================================
def get_eye_roi(frame, landmarks, eye_indices):
    h, w, _ = frame.shape
    points = []

    for idx in eye_indices:
        landmark = landmarks[idx]
        x = int(landmark.x * w)
        y = int(landmark.y * h)
        points.append((x, y))

    xs = [point[0] for point in points]
    ys = [point[1] for point in points]

    min_x = min(xs)
    max_x = max(xs)
    min_y = min(ys)
    max_y = max(ys)

    eye_width = max_x - min_x

    if eye_width <= 0:
        return None, None

    pad_x = int(0.30 * eye_width)
    pad_y = int(0.60 * eye_width)

    x1 = max(0, min_x - pad_x)
    x2 = min(w, max_x + pad_x)
    y1 = max(0, min_y - pad_y)
    y2 = min(h, max_y + pad_y)

    if x2 <= x1 or y2 <= y1:
        return None, None

    roi = frame[y1:y2, x1:x2]
    return roi, (x1, y1, x2, y2)

# ============================================================
# LANDMARK DISTANCE
# ============================================================
def landmark_distance(landmarks, index1, index2, frame_width, frame_height):
    p1 = landmarks[index1]
    p2 = landmarks[index2]

    x1 = p1.x * frame_width
    y1 = p1.y * frame_height
    x2 = p2.x * frame_width
    y2 = p2.y * frame_height

    dx = x2 - x1
    dy = y2 - y1

    return (dx * dx + dy * dy) ** 0.5

# ============================================================
# CALCULATE MAR
# ============================================================
def calculate_mar(landmarks, frame_width, frame_height):
    mouth_width = landmark_distance(
        landmarks,
        MOUTH_LEFT_INNER,
        MOUTH_RIGHT_INNER,
        frame_width,
        frame_height
    )

    if mouth_width <= 0:
        return 0.0

    vertical_1 = landmark_distance(
        landmarks,
        MOUTH_TOP,
        MOUTH_BOTTOM,
        frame_width,
        frame_height
    )

    vertical_2 = landmark_distance(
        landmarks,
        MOUTH_TOP_LEFT,
        MOUTH_BOTTOM_LEFT,
        frame_width,
        frame_height
    )

    vertical_3 = landmark_distance(
        landmarks,
        MOUTH_TOP_RIGHT,
        MOUTH_BOTTOM_RIGHT,
        frame_width,
        frame_height
    )

    vertical_average = (vertical_1 + vertical_2 + vertical_3) / 3.0
    mar = vertical_average / mouth_width

    return mar

# ============================================================
# PREDICT EYE
# ============================================================
def predict_eye(eye):
    tensor = preprocess_eye(eye)

    with torch.no_grad():
        output = model(tensor)
        probabilities = torch.softmax(output, dim=1)
        confidence, predicted = torch.max(probabilities, dim=1)

    class_id = predicted.item()
    confidence = confidence.item()

    return LABELS[class_id], confidence

# ============================================================
# ESP32-CAM
# ============================================================
ESP32_IP = "10.10.48.203"
cap = cv2.VideoCapture(f"http://{ESP32_IP}:81/stream")

if not cap.isOpened():
    print("ERROR: Cannot open ESP32-CAM.")
    exit()

cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)

# ============================================================
# FPS
# ============================================================
prev_time = time.time()
fps = 0.0

# ============================================================
# MAIN LOOP
# ============================================================
while True:
    ret, frame = cap.read()

    if not ret:
        print("ERROR: Cannot read ESP32-CAM.")
        break

    # Mirror
    frame = cv2.flip(frame, 1)

    # --------------------------------------------------------
    # MediaPipe
    # --------------------------------------------------------
    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    results = face_mesh.process(rgb)

    left_result = None
    right_result = None
    mar = 0.0

    # ========================================================
    # FACE DETECTED
    # ========================================================
    if results.multi_face_landmarks:
        face_landmarks = results.multi_face_landmarks[0]
        landmarks = face_landmarks.landmark

        h, w, _ = frame.shape

        # ====================================================
        # LEFT EYE
        # ====================================================
        left_eye, left_box = get_eye_roi(frame, landmarks, LEFT_EYE)

        if left_eye is not None:
            label, confidence = predict_eye(left_eye)
            left_result = (label, confidence)

            x1, y1, x2, y2 = left_box

            cv2.rectangle(
                frame,
                (x1, y1),
                (x2, y2),
                (0, 255, 0),
                2
            )

            cv2.putText(
                frame,
                f"L: {label} {confidence * 100:.1f}%",
                (x1, max(20, y1 - 8)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                (0, 255, 0),
                2
            )

        # ====================================================
        # RIGHT EYE
        # ====================================================
        right_eye, right_box = get_eye_roi(
            frame,
            landmarks,
            RIGHT_EYE
        )

        if right_eye is not None:
            label, confidence = predict_eye(right_eye)
            right_result = (label, confidence)

            x1, y1, x2, y2 = right_box

            cv2.rectangle(
                frame,
                (x1, y1),
                (x2, y2),
                (255, 0, 0),
                2
            )

            cv2.putText(
                frame,
                f"R: {label} {confidence * 100:.1f}%",
                (x1, max(20, y1 - 8)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                (255, 0, 0),
                2
            )

        # ====================================================
        # MOUTH
        # ====================================================
        mar = calculate_mar(
            landmarks,
            w,
            h
        )

    # ========================================================
    # EYE ANALYSIS
    # ========================================================
    both_eyes_closed = False

    if left_result is not None and right_result is not None:
        left_label, left_confidence = left_result
        right_label, right_confidence = right_result

        both_eyes_closed = (
            left_label == "Closed"
            and
            right_label == "Closed"
        )

        if both_eyes_closed:
            closed_frames += 1
        else:
            closed_frames = 0

    else:
        closed_frames = 0

    # ========================================================
    # MOUTH ANALYSIS
    # ========================================================
    if mar >= MAR_HIGH_THRESHOLD:
        mouth_open_frames += 1

    elif mar < MAR_LOW_THRESHOLD:
        if mouth_open_frames >= YAWN_START_THRESHOLD:
            recent_yawn_frames = YAWN_DISPLAY_FRAMES

        mouth_open_frames = 0

    # ========================================================
    # YAWN DISPLAY TIMER
    # ========================================================
    if recent_yawn_frames > 0:
        recent_yawn_frames -= 1

    # ========================================================
    # DRIVER STATE
    # ========================================================
    if closed_frames >= CLOSED_THRESHOLD:
        driver_state = "DROWSY"

    elif mouth_open_frames >= PROLONGED_MOUTH_THRESHOLD:
        driver_state = "DROWSY"

    elif recent_yawn_frames > 0:
        driver_state = "YAWN"

    elif left_result is not None and right_result is not None:
        driver_state = "ACTIVE"

    else:
        driver_state = "UNKNOWN"

    # ========================================================
    # FPS
    # ========================================================
    current_time = time.time()
    elapsed = current_time - prev_time

    if elapsed > 0:
        fps = 1.0 / elapsed

    prev_time = current_time

    cv2.putText(
        frame,
        f"FPS: {fps:.1f}",
        (10, 30),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.7,
        (0, 255, 255),
        2
    )

    # ========================================================
    # EYE STATUS
    # ========================================================
    if left_result is not None:
        label, confidence = left_result

        cv2.putText(
            frame,
            f"LEFT : {label}",
            (10, 60),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.65,
            (0, 255, 0),
            2
        )

    if right_result is not None:
        label, confidence = right_result

        cv2.putText(
            frame,
            f"RIGHT: {label}",
            (10, 90),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.65,
            (0, 255, 0),
            2
        )

    # ========================================================
    # MAR
    # ========================================================
    cv2.putText(
        frame,
        f"MAR: {mar:.2f}",
        (10, 120),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.65,
        (0, 255, 255),
        2
    )

    # ========================================================
    # MOUTH COUNTER
    # ========================================================
    cv2.putText(
        frame,
        f"Mouth frames: {mouth_open_frames}",
        (10, 150),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.65,
        (255, 255, 255),
        2
    )

    # ========================================================
    # EYE COUNTER
    # ========================================================
    cv2.putText(
        frame,
        f"Closed frames: {closed_frames}",
        (10, 180),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.65,
        (255, 255, 255),
        2
    )

    # ========================================================
    # YAWN TIMER
    # ========================================================
    cv2.putText(
        frame,
        f"Yawn timer: {recent_yawn_frames}",
        (10, 210),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.65,
        (255, 255, 255),
        2
    )

    # ========================================================
    # DRIVER STATE
    # ========================================================
    if driver_state == "DROWSY":
        state_color = (0, 0, 255)

    elif driver_state == "YAWN":
        state_color = (0, 165, 255)

    elif driver_state == "ACTIVE":
        state_color = (0, 255, 0)

    else:
        state_color = (0, 255, 255)

    cv2.putText(
        frame,
        f"STATE: {driver_state}",
        (10, 245),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.8,
        state_color,
        2
    )

    # ========================================================
    # SHOW
    # ========================================================
    cv2.imshow(
        "Driver Drowsiness - State Machine",
        frame
    )

    # ========================================================
    # Q TO EXIT
    # ========================================================
    key = cv2.waitKey(1) & 0xFF

    if key == ord("q"):
        break

# ============================================================
# CLEANUP
# ============================================================
cap.release()
cv2.destroyAllWindows()
face_mesh.close()
print("Program stopped.")