import cv2
import torch
import torch.nn as nn
import mediapipe as mp
import numpy as np
import time
from collections import deque
from pathlib import Path

# ============================================================
# CONFIG
# ============================================================
BASE_DIR = Path(__file__).resolve().parent.parent
MODEL_PATH = BASE_DIR / "models" / "drowsiness_model.pth"

ESP32_IP = "10.10.48.203"  # Change this if the ESP32-CAM IP changes
STREAM_URL = f"http://{ESP32_IP}:81/stream"

# Camera options:
# "AUTO"   = try ESP32-CAM first, then use laptop webcam if stream fails
# "ESP32"  = use only ESP32-CAM
# "LAPTOP" = use only laptop webcam
CAMERA_MODE = "LAPTOP"
LAPTOP_CAMERA_INDEX = 0
LAPTOP_CAMERA_WIDTH = 640
LAPTOP_CAMERA_HEIGHT = 480
CAMERA_STARTUP_READ_ATTEMPTS = 4
CAMERA_READ_FAILURES_BEFORE_FALLBACK = 3

IMAGE_SIZE = (145, 145)
LABELS = ["Closed", "Open", "no_yawn", "yawn"]

# MediaPipe performance
PROCESS_WIDTH = 320
REFINE_LANDMARKS = False

# Eye / mouth temporal thresholds, in seconds
CLOSED_EYES_SECONDS = 0.5
MAR_HIGH_THRESHOLD = 0.50
MAR_LOW_THRESHOLD = 0.40
YAWN_MIN_DURATION = 0.5
YAWN_DISPLAY_SECONDS = 2.0
PROLONGED_MOUTH_SECONDS = 1.5

# Head pose
YAW_START_THRESHOLD = 28.0
YAW_END_THRESHOLD = 18.0
DISTRACTED_SECONDS = 2.0
TURN_CONFIRM_SECONDS = 0.35
STRAIGHT_CONFIRM_SECONDS = 0.40
YAW_SIGN = 1

SMOOTHING_FRAMES = 5
CALIBRATION_FRAMES = 30
MIN_CALIBRATION_SAMPLES = 10
CALIBRATION_MAX_RAW_YAW = 35.0
EYE_MAX_RAW_YAW_BEFORE_CALIBRATION = 28.0

# Allow natural pitch/roll changes during a genuine head turn
MAX_RELATIVE_PITCH_FOR_TURN = 60.0
MAX_RELATIVE_ROLL_FOR_TURN = 55.0

# Hold a known turn during a short tracking dropout
POSE_LOST_RESET_SECONDS = 1.4

# Eye CNN is trusted only when the face is sufficiently frontal
EYE_MAX_RELATIVE_YAW = 22.0
EYE_MAX_RELATIVE_PITCH = 28.0
EYE_MAX_RELATIVE_ROLL = 30.0


# ============================================================
# CNN MODEL
# ============================================================
class DrowsinessCNN(nn.Module):
    def __init__(self):
        super(DrowsinessCNN, self).__init__()

        self.conv1 = nn.Conv2d(
            3, 32, kernel_size=3, padding=1
        )
        self.conv2 = nn.Conv2d(
            32, 64, kernel_size=3, padding=1
        )
        self.conv3 = nn.Conv2d(
            64, 128, kernel_size=3, padding=1
        )

        self.pool = nn.MaxPool2d(2, 2)
        self.relu = nn.ReLU()

        self.fc1 = nn.Linear(128 * 18 * 18, 512)
        self.dropout = nn.Dropout(0.5)
        self.fc2 = nn.Linear(512, 4)

    def forward(self, x):
        x = self.pool(self.relu(self.conv1(x)))
        x = self.pool(self.relu(self.conv2(x)))
        x = self.pool(self.relu(self.conv3(x)))

        x = x.view(x.size(0), -1)
        x = self.relu(self.fc1(x))
        x = self.dropout(x)

        return self.fc2(x)


# ============================================================
# LOAD CNN
# ============================================================
device = torch.device(
    "cuda" if torch.cuda.is_available() else "cpu"
)

print("Device:", device)
print("Loading CNN model...")

model = DrowsinessCNN().to(device)

try:
    model.load_state_dict(
        torch.load(MODEL_PATH, map_location=device)
    )
except Exception as exc:
    print(f"ERROR: Could not load model: {exc}")
    raise SystemExit(1)

model.eval()
print("CNN model loaded successfully!")


# ============================================================
# MEDIAPIPE
# ============================================================
mp_face_mesh = mp.solutions.face_mesh

face_mesh = mp_face_mesh.FaceMesh(
    static_image_mode=False,
    max_num_faces=1,
    refine_landmarks=REFINE_LANDMARKS,
    min_detection_confidence=0.5,
    min_tracking_confidence=0.5,
)


# ============================================================
# LANDMARKS
# ============================================================
LEFT_EYE = [33, 133, 159, 145, 160, 144]
RIGHT_EYE = [362, 263, 386, 374, 387, 373]

MOUTH_LEFT_INNER = 78
MOUTH_RIGHT_INNER = 308
MOUTH_TOP = 13
MOUTH_BOTTOM = 14

MOUTH_TOP_LEFT = 82
MOUTH_BOTTOM_LEFT = 87
MOUTH_TOP_RIGHT = 312
MOUTH_BOTTOM_RIGHT = 317

HEAD_LANDMARK_IDS = [1, 152, 33, 263, 61, 291]

FACE_MODEL_POINTS = np.array(
    [
        (0.0, 0.0, 0.0),
        (0.0, 330.0, -65.0),
        (-225.0, -170.0, -135.0),
        (225.0, -170.0, -135.0),
        (-150.0, 150.0, -125.0),
        (150.0, 150.0, -125.0),
    ],
    dtype=np.float64,
)


# ============================================================
# IMAGE / ROI HELPERS
# ============================================================
def preprocess_eye(eye):
    eye = cv2.resize(eye, IMAGE_SIZE)
    eye = cv2.cvtColor(eye, cv2.COLOR_BGR2RGB)

    eye = eye.astype(np.float32) / 255.0
    eye = (eye - 0.5) / 0.5
    eye = np.ascontiguousarray(
        eye.transpose(2, 0, 1)
    )

    return torch.from_numpy(eye).unsqueeze(0).to(device)


def get_eye_roi(frame, landmarks, eye_indices):
    h, w = frame.shape[:2]

    points = []
    for index in eye_indices:
        point = landmarks[index]
        points.append(
            (int(point.x * w), int(point.y * h))
        )

    xs = [point[0] for point in points]
    ys = [point[1] for point in points]

    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)

    eye_width = max_x - min_x

    if eye_width < 8:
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

    if (
        roi.size == 0
        or roi.shape[0] < 5
        or roi.shape[1] < 5
    ):
        return None, None

    return roi, (x1, y1, x2, y2)


def predict_eye(eye):
    """Predict eye state using only Closed and Open classes."""
    tensor = preprocess_eye(eye)

    with torch.inference_mode():
        output = model(tensor)

        # Output order:
        # Closed=0, Open=1, no_yawn=2, yawn=3
        eye_logits = output[:, :2]
        probabilities = torch.softmax(eye_logits, dim=1)

        confidence, predicted = torch.max(
            probabilities, dim=1
        )

    class_id = int(predicted.item())

    return (
        LABELS[class_id],
        float(confidence.item()),
    )


def landmark_distance(
    landmarks,
    index1,
    index2,
    frame_width,
    frame_height,
):
    p1 = landmarks[index1]
    p2 = landmarks[index2]

    x1, y1 = p1.x * frame_width, p1.y * frame_height
    x2, y2 = p2.x * frame_width, p2.y * frame_height

    return float(np.hypot(x2 - x1, y2 - y1))


def calculate_mar(landmarks, frame_width, frame_height):
    mouth_width = landmark_distance(
        landmarks,
        MOUTH_LEFT_INNER,
        MOUTH_RIGHT_INNER,
        frame_width,
        frame_height,
    )

    if mouth_width <= 0:
        return 0.0

    verticals = [
        landmark_distance(
            landmarks,
            MOUTH_TOP,
            MOUTH_BOTTOM,
            frame_width,
            frame_height,
        ),
        landmark_distance(
            landmarks,
            MOUTH_TOP_LEFT,
            MOUTH_BOTTOM_LEFT,
            frame_width,
            frame_height,
        ),
        landmark_distance(
            landmarks,
            MOUTH_TOP_RIGHT,
            MOUTH_BOTTOM_RIGHT,
            frame_width,
            frame_height,
        ),
    ]

    return float(np.mean(verticals) / mouth_width)


def wrap_angle(angle):
    """Wrap an angle to [-180, 180)."""
    return (float(angle) + 180.0) % 360.0 - 180.0


def angle_difference(angle, baseline):
    """Smallest signed angular difference, accounting for wraparound."""
    return wrap_angle(float(angle) - float(baseline))


def estimate_head_pose(frame, landmarks):
    height, width = frame.shape[:2]

    image_points = np.array(
        [
            (
                landmarks[index].x * width,
                landmarks[index].y * height,
            )
            for index in HEAD_LANDMARK_IDS
        ],
        dtype=np.float64,
    )

    focal_length = float(width)
    center = (width / 2.0, height / 2.0)

    camera_matrix = np.array(
        [
            [focal_length, 0, center[0]],
            [0, focal_length, center[1]],
            [0, 0, 1],
        ],
        dtype=np.float64,
    )

    distortion = np.zeros((4, 1), dtype=np.float64)

    try:
        success, rotation_vector, translation_vector = (
            cv2.solvePnP(
                FACE_MODEL_POINTS,
                image_points,
                camera_matrix,
                distortion,
                flags=cv2.SOLVEPNP_ITERATIVE,
            )
        )

        if not success:
            return None

        rotation_matrix, _ = cv2.Rodrigues(rotation_vector)

        angles, _, _, _, _, _ = cv2.RQDecomp3x3(
            rotation_matrix
        )

        pitch = wrap_angle(angles[0])
        yaw = wrap_angle(angles[1])
        roll = wrap_angle(angles[2])

        if not np.all(
            np.isfinite([yaw, pitch, roll])
        ):
            return None

        return yaw, pitch, roll, image_points

    except cv2.error:
        return None


def draw_label(
    frame,
    text,
    position,
    color=(255, 255, 255),
    scale=0.58,
    thickness=2,
):
    cv2.putText(
        frame,
        text,
        position,
        cv2.FONT_HERSHEY_SIMPLEX,
        scale,
        color,
        thickness,
        cv2.LINE_AA,
    )


# ============================================================
# HEAD TURN STATE
# ============================================================
def update_turn_state(relative_yaw, now):
    global turn_direction, turn_start_time
    global turn_candidate, turn_candidate_since
    global straight_candidate_since

    if turn_direction == "STRAIGHT":
        if relative_yaw >= YAW_START_THRESHOLD:
            candidate = "RIGHT"
        elif relative_yaw <= -YAW_START_THRESHOLD:
            candidate = "LEFT"
        else:
            candidate = None

        if candidate is None:
            turn_candidate = None
            turn_candidate_since = None

        elif candidate != turn_candidate:
            turn_candidate = candidate
            turn_candidate_since = now

        elif (
            turn_candidate_since is not None
            and now - turn_candidate_since >= TURN_CONFIRM_SECONDS
        ):
            turn_direction = candidate
            turn_start_time = now

            turn_candidate = None
            turn_candidate_since = None
            straight_candidate_since = None

    else:
        if turn_direction == "RIGHT":
            returning_straight = (
                relative_yaw <= YAW_END_THRESHOLD
            )
        else:
            returning_straight = (
                relative_yaw >= -YAW_END_THRESHOLD
            )

        if returning_straight:
            if straight_candidate_since is None:
                straight_candidate_since = now

            elif (
                now - straight_candidate_since
                >= STRAIGHT_CONFIRM_SECONDS
            ):
                turn_direction = "STRAIGHT"
                turn_start_time = None

                turn_candidate = None
                turn_candidate_since = None
                straight_candidate_since = None

        else:
            straight_candidate_since = None


# ============================================================
# CAMERA HELPERS
# ============================================================
def open_esp32_camera():
    """Open ESP32-CAM and verify that at least one frame can be read."""
    camera = None

    try:
        # Prevent an unavailable ESP32 stream from blocking startup indefinitely.
        try:
            params = [
                cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 3000,
                cv2.CAP_PROP_READ_TIMEOUT_MSEC, 1500,
            ]

            camera = cv2.VideoCapture(
                STREAM_URL,
                cv2.CAP_FFMPEG,
                params,
            )

        except Exception:
            camera = cv2.VideoCapture(STREAM_URL)

        # If the timeout parameters are unsupported, try default OpenCV backend.
        if camera is None or not camera.isOpened():
            if camera is not None:
                camera.release()

            camera = cv2.VideoCapture(STREAM_URL)

        if not camera.isOpened():
            camera.release()
            return None, None

        camera.set(cv2.CAP_PROP_BUFFERSIZE, 1)

        for _ in range(CAMERA_STARTUP_READ_ATTEMPTS):
            ret, first_frame = camera.read()

            if ret and first_frame is not None:
                return camera, first_frame

            time.sleep(0.10)

    except Exception as exc:
        print(f"ESP32-CAM open/read error: {exc}")

    if camera is not None:
        camera.release()

    return None, None


def open_laptop_camera():
    """Try common Windows webcam backends and return the first valid frame."""
    backends = []

    if hasattr(cv2, "CAP_DSHOW"):
        backends.append(cv2.CAP_DSHOW)

    if hasattr(cv2, "CAP_MSMF"):
        backends.append(cv2.CAP_MSMF)

    backends.append(cv2.CAP_ANY)

    tried = set()

    for backend in backends:
        if backend in tried:
            continue

        tried.add(backend)
        camera = None

        try:
            camera = cv2.VideoCapture(
                LAPTOP_CAMERA_INDEX,
                backend,
            )

            if not camera.isOpened():
                camera.release()
                continue

            camera.set(
                cv2.CAP_PROP_FRAME_WIDTH,
                LAPTOP_CAMERA_WIDTH,
            )
            camera.set(
                cv2.CAP_PROP_FRAME_HEIGHT,
                LAPTOP_CAMERA_HEIGHT,
            )
            camera.set(cv2.CAP_PROP_BUFFERSIZE, 1)

            # Some webcams need a few frames to warm up.
            for _ in range(12):
                ret, first_frame = camera.read()

                if ret and first_frame is not None:
                    return camera, first_frame

                time.sleep(0.10)

        except Exception as exc:
            print(f"Laptop camera backend error: {exc}")

        if camera is not None:
            camera.release()

    return None, None


def reset_state_after_camera_switch():
    """Reset pose calibration because the two camera positions may differ."""
    global baseline_yaw, baseline_pitch, baseline_roll
    global turn_direction, turn_start_time
    global turn_candidate, turn_candidate_since
    global straight_candidate_since
    global pose_missing_since, closed_since, mouth_open_since
    global recent_yawn_until, fps, resolution_printed

    yaw_history.clear()
    pitch_history.clear()
    roll_history.clear()

    calibration_yaw_history.clear()
    calibration_pitch_history.clear()
    calibration_roll_history.clear()

    loop_times.clear()

    baseline_yaw = None
    baseline_pitch = None
    baseline_roll = None

    turn_direction = "STRAIGHT"
    turn_start_time = None

    turn_candidate = None
    turn_candidate_since = None
    straight_candidate_since = None

    pose_missing_since = None
    closed_since = None
    mouth_open_since = None
    recent_yawn_until = 0.0

    fps = 0.0
    resolution_printed = False


# ============================================================
# CAMERA STARTUP
# ============================================================
if CAMERA_MODE not in ("AUTO", "ESP32", "LAPTOP"):
    raise ValueError(
        'CAMERA_MODE must be "AUTO", "ESP32", or "LAPTOP".'
    )

cap = None
pending_frame = None
active_camera = None
camera_read_failures = 0

# Try ESP32-CAM first in AUTO or ESP32 mode.
if CAMERA_MODE in ("AUTO", "ESP32"):
    print("Trying ESP32-CAM:", STREAM_URL)

    cap, pending_frame = open_esp32_camera()

    if cap is not None:
        active_camera = "ESP32"
        print("ESP32-CAM connected and first frame received.")

    elif CAMERA_MODE == "ESP32":
        print(
            "ERROR: ESP32-CAM is unavailable "
            "and CAMERA_MODE='ESP32'."
        )

# If ESP32 is not available, automatically try laptop webcam.
if cap is None and CAMERA_MODE in ("AUTO", "LAPTOP"):
    if CAMERA_MODE == "LAPTOP":
        print("Using laptop webcam index", LAPTOP_CAMERA_INDEX)
    else:
        print(
            "ESP32-CAM unavailable. Trying laptop webcam index",
            LAPTOP_CAMERA_INDEX,
        )

    cap, pending_frame = open_laptop_camera()

    if cap is not None:
        active_camera = "LAPTOP"
        print("Laptop webcam connected.")
    else:
        print(
            "ERROR: Could not open ESP32-CAM "
            "or laptop webcam."
        )

if cap is None:
    face_mesh.close()
    raise SystemExit(1)

print(f"Active camera: {active_camera}")
print("INTEGRATED VERSION: V3 (based on tested V2)")
print("Look straight, keep your head still, then press C to calibrate.")
print("Press Q to quit.")


# ============================================================
# STATE VARIABLES
# ============================================================
yaw_history = deque(maxlen=SMOOTHING_FRAMES)
pitch_history = deque(maxlen=SMOOTHING_FRAMES)
roll_history = deque(maxlen=SMOOTHING_FRAMES)

calibration_yaw_history = deque(
    maxlen=CALIBRATION_FRAMES
)
calibration_pitch_history = deque(
    maxlen=CALIBRATION_FRAMES
)
calibration_roll_history = deque(
    maxlen=CALIBRATION_FRAMES
)

loop_times = deque(maxlen=20)

baseline_yaw = None
baseline_pitch = None
baseline_roll = None

turn_direction = "STRAIGHT"
turn_start_time = None

turn_candidate = None
turn_candidate_since = None
straight_candidate_since = None

pose_missing_since = None
closed_since = None
mouth_open_since = None
recent_yawn_until = 0.0

fps = 0.0
resolution_printed = False


# ============================================================
# MAIN LOOP
# ============================================================
try:
    while True:
        loop_start = time.perf_counter()
        now = time.monotonic()

        # ----------------------------------------------------
        # READ CAMERA
        # ----------------------------------------------------
        read_start = time.perf_counter()

        # Use the verified startup frame first.
        if pending_frame is not None:
            ret, frame = True, pending_frame
            pending_frame = None
        else:
            ret, frame = cap.read()

        read_ms = (
            time.perf_counter() - read_start
        ) * 1000.0

        # ----------------------------------------------------
        # CAMERA FAILURE / FALLBACK
        # ----------------------------------------------------
        if not ret or frame is None:
            camera_read_failures += 1

            # Tolerate a couple of transient MJPEG read failures.
            if (
                CAMERA_MODE == "AUTO"
                and active_camera == "ESP32"
                and camera_read_failures
                < CAMERA_READ_FAILURES_BEFORE_FALLBACK
            ):
                print(
                    f"ESP32-CAM frame read failed "
                    f"({camera_read_failures}/"
                    f"{CAMERA_READ_FAILURES_BEFORE_FALLBACK}); "
                    "retrying..."
                )

                time.sleep(0.05)
                continue

            # After repeated ESP32 errors, switch to the laptop webcam.
            if (
                CAMERA_MODE == "AUTO"
                and active_camera == "ESP32"
            ):
                print(
                    "ESP32-CAM stream failed repeatedly. "
                    "Switching to laptop webcam..."
                )

                cap.release()
                new_cap, new_frame = open_laptop_camera()

                if new_cap is not None and new_frame is not None:
                    cap = new_cap
                    frame = new_frame
                    ret = True
                    active_camera = "LAPTOP"
                    camera_read_failures = 0

                    # Different camera angles require recalibration.
                    reset_state_after_camera_switch()

                    loop_start = time.perf_counter()
                    now = time.monotonic()

                    print(
                        "Laptop webcam connected. "
                        "Please look straight and press C "
                        "to calibrate again."
                    )

                else:
                    print(
                        "ERROR: ESP32-CAM failed and laptop "
                        "webcam could not be opened."
                    )
                    break

            else:
                print(
                    f"ERROR: Cannot read {active_camera} camera."
                )
                break

        else:
            camera_read_failures = 0

        if not resolution_printed:
            h0, w0 = frame.shape[:2]
            print(f"Camera resolution: {w0}x{h0}")
            resolution_printed = True

        original_h, original_w = frame.shape[:2]

        # ----------------------------------------------------
        # RESIZE FOR MEDIAPIPE
        # ----------------------------------------------------
        if original_w > PROCESS_WIDTH:
            process_h = max(
                1,
                int(
                    original_h
                    * PROCESS_WIDTH
                    / original_w
                ),
            )

            process_frame = cv2.resize(
                frame,
                (PROCESS_WIDTH, process_h),
                interpolation=cv2.INTER_AREA,
            )
        else:
            process_frame = frame

        rgb = cv2.cvtColor(
            process_frame,
            cv2.COLOR_BGR2RGB,
        )

        # ----------------------------------------------------
        # MEDIAPIPE - ONE PASS
        # ----------------------------------------------------
        mesh_start = time.perf_counter()

        results = face_mesh.process(rgb)

        mesh_ms = (
            time.perf_counter() - mesh_start
        ) * 1000.0

        face_detected = bool(
            results.multi_face_landmarks
        )

        left_result = None
        right_result = None

        mar = 0.0

        head_yaw = None
        head_pitch = None
        head_roll = None

        relative_yaw = None

        turn_duration = 0.0

        eye_ms = 0.0
        head_ms = 0.0

        mouth_duration = 0.0
        eye_closed_duration = 0.0

        head_status = "UNAVAILABLE"
        eyes_status = "WAITING"

        pose_valid = False
        head_turn_reliable = False
        eye_tracking_allowed = False

        image_points = None
        yawn_active = now < recent_yawn_until

        # ====================================================
        # FACE DETECTED
        # ====================================================
        if face_detected:
            landmarks = (
                results.multi_face_landmarks[0].landmark
            )

            # -----------------------------------------------
            # HEAD POSE FIRST
            # -----------------------------------------------
            head_start = time.perf_counter()

            pose = estimate_head_pose(
                frame,
                landmarks,
            )

            head_ms = (
                time.perf_counter() - head_start
            ) * 1000.0

            if pose is not None:
                pose_missing_since = None

                (
                    raw_yaw,
                    raw_pitch,
                    raw_roll,
                    image_points,
                ) = pose

                yaw_history.append(raw_yaw)
                pitch_history.append(raw_pitch)
                roll_history.append(raw_roll)

                # Median smoothing limits sudden landmark jumps.
                head_yaw = float(
                    np.median(np.asarray(yaw_history))
                )
                head_pitch = float(
                    np.median(np.asarray(pitch_history))
                )
                head_roll = float(
                    np.median(np.asarray(roll_history))
                )

                pose_valid = True

                for point in image_points:
                    cv2.circle(
                        frame,
                        (
                            int(point[0]),
                            int(point[1]),
                        ),
                        2,
                        (255, 255, 0),
                        -1,
                    )

                # Only collect raw-yaw samples when roughly frontal.
                if abs(raw_yaw) <= CALIBRATION_MAX_RAW_YAW:
                    calibration_yaw_history.append(
                        head_yaw
                    )
                    calibration_pitch_history.append(
                        head_pitch
                    )
                    calibration_roll_history.append(
                        head_roll
                    )

                # --------------------------------------------
                # BEFORE CALIBRATION
                # --------------------------------------------
                if baseline_yaw is None:
                    head_status = (
                        "CALIBRATE - LOOK STRAIGHT"
                    )

                    eye_tracking_allowed = (
                        abs(head_yaw)
                        <= EYE_MAX_RAW_YAW_BEFORE_CALIBRATION
                    )

                # --------------------------------------------
                # AFTER CALIBRATION
                # --------------------------------------------
                else:
                    relative_yaw = (
                        angle_difference(
                            head_yaw,
                            baseline_yaw,
                        )
                        * YAW_SIGN
                    )

                    relative_pitch = angle_difference(
                        head_pitch,
                        baseline_pitch,
                    )

                    relative_roll = angle_difference(
                        head_roll,
                        baseline_roll,
                    )

                    # Pitch/roll do not directly cancel yaw tracking.
                    pose_orientation_valid = (
                        abs(relative_pitch)
                        <= MAX_RELATIVE_PITCH_FOR_TURN
                        and abs(relative_roll)
                        <= MAX_RELATIVE_ROLL_FOR_TURN
                    )

                    head_turn_reliable = True

                    update_turn_state(
                        relative_yaw,
                        now,
                    )

                    if turn_direction != "STRAIGHT":
                        turn_duration = (
                            max(
                                0.0,
                                now - turn_start_time,
                            )
                            if turn_start_time is not None
                            else 0.0
                        )

                        if turn_duration >= DISTRACTED_SECONDS:
                            head_status = (
                                f"DISTRACTED - {turn_direction}"
                            )
                        else:
                            head_status = (
                                f"TURN {turn_direction}"
                            )

                    elif turn_candidate is not None:
                        head_status = (
                            f"TURNING {turn_candidate}"
                        )

                    elif pose_orientation_valid:
                        head_status = "LOOKING STRAIGHT"

                    else:
                        head_status = "HEAD TILT - CHECK"

                    # CNN receives eye crops only near the frontal pose.
                    eye_tracking_allowed = (
                        abs(relative_yaw)
                        <= EYE_MAX_RELATIVE_YAW
                        and abs(relative_pitch)
                        <= EYE_MAX_RELATIVE_PITCH
                        and abs(relative_roll)
                        <= EYE_MAX_RELATIVE_ROLL
                    )

            else:
                head_status = "POSE UNAVAILABLE"

                if pose_missing_since is None:
                    pose_missing_since = now

            # -----------------------------------------------
            # EYES - CNN
            # -----------------------------------------------
            eye_start = time.perf_counter()

            if eye_tracking_allowed:
                left_eye, left_box = get_eye_roi(
                    frame,
                    landmarks,
                    LEFT_EYE,
                )

                right_eye, right_box = get_eye_roi(
                    frame,
                    landmarks,
                    RIGHT_EYE,
                )

                if left_eye is not None:
                    left_result = predict_eye(left_eye)

                    x1, y1, x2, y2 = left_box

                    cv2.rectangle(
                        frame,
                        (x1, y1),
                        (x2, y2),
                        (0, 255, 0),
                        1,
                    )

                    draw_label(
                        frame,
                        f"L: {left_result[0]} "
                        f"{left_result[1] * 100:.0f}%",
                        (x1, max(16, y1 - 4)),
                        (0, 255, 0),
                        0.42,
                        1,
                    )

                if right_eye is not None:
                    right_result = predict_eye(right_eye)

                    x1, y1, x2, y2 = right_box

                    cv2.rectangle(
                        frame,
                        (x1, y1),
                        (x2, y2),
                        (255, 0, 0),
                        1,
                    )

                    draw_label(
                        frame,
                        f"R: {right_result[0]} "
                        f"{right_result[1] * 100:.0f}%",
                        (x1, max(16, y1 - 4)),
                        (255, 0, 0),
                        0.42,
                        1,
                    )

                eyes_status = (
                    "TRACKING"
                    if (
                        left_result is not None
                        or right_result is not None
                    )
                    else "ROI UNAVAILABLE"
                )

            elif baseline_yaw is None:
                eyes_status = "WAIT FOR POSE / CALIBRATE"

            elif not pose_valid:
                eyes_status = "POSE UNAVAILABLE"

            elif (
                relative_yaw is not None
                and abs(relative_yaw) > EYE_MAX_RELATIVE_YAW
            ):
                eyes_status = "SKIP - HEAD TURNED"

            else:
                eyes_status = "SKIP - HEAD TILT"

            eye_ms = (
                time.perf_counter() - eye_start
            ) * 1000.0

            # -----------------------------------------------
            # MOUTH - MAR
            # -----------------------------------------------
            mar = calculate_mar(
                landmarks,
                original_w,
                original_h,
            )

            mouth_points = []

            for index in [
                61, 291, 78, 308, 13,
                14, 82, 87, 312, 317
            ]:
                point = landmarks[index]

                mouth_points.append(
                    (
                        int(point.x * original_w),
                        int(point.y * original_h),
                    )
                )

            mxs = [point[0] for point in mouth_points]
            mys = [point[1] for point in mouth_points]

            pad = max(
                1,
                int(max(mxs) - min(mxs)),
            )

            x1 = max(
                0,
                min(mxs) - int(0.20 * pad),
            )
            x2 = min(
                original_w,
                max(mxs) + int(0.20 * pad),
            )

            y1 = max(
                0,
                min(mys) - int(0.20 * pad),
            )
            y2 = min(
                original_h,
                max(mys) + int(0.20 * pad),
            )

            if x2 > x1 and y2 > y1:
                cv2.rectangle(
                    frame,
                    (x1, y1),
                    (x2, y2),
                    (0, 255, 255),
                    1,
                )

            # -----------------------------------------------
            # MOUTH OPENING / YAWN
            # -----------------------------------------------
            if mar >= MAR_HIGH_THRESHOLD:
                if mouth_open_since is None:
                    mouth_open_since = now

            elif mar < MAR_LOW_THRESHOLD:
                if mouth_open_since is not None:
                    open_duration = (
                        now - mouth_open_since
                    )

                    if open_duration >= YAWN_MIN_DURATION:
                        recent_yawn_until = (
                            now + YAWN_DISPLAY_SECONDS
                        )

                    mouth_open_since = None

            if mouth_open_since is not None:
                mouth_duration = (
                    now - mouth_open_since
                )

            # -----------------------------------------------
            # EYE TEMPORAL LOGIC
            # -----------------------------------------------
            if (
                eye_tracking_allowed
                and left_result is not None
                and right_result is not None
            ):
                both_closed = (
                    left_result[0] == "Closed"
                    and right_result[0] == "Closed"
                )

                if both_closed:
                    if closed_since is None:
                        closed_since = now
                else:
                    closed_since = None

            else:
                closed_since = None

            if closed_since is not None:
                eye_closed_duration = (
                    now - closed_since
                )

        else:
            # No face-lost alarm. Pause face-dependent analysis.
            if pose_missing_since is None:
                pose_missing_since = now

            closed_since = None
            mouth_open_since = None

            yaw_history.clear()
            pitch_history.clear()
            roll_history.clear()

            eyes_status = "UNAVAILABLE"
            head_status = "UNAVAILABLE"

        # ====================================================
        # TEMPORARY POSE / LANDMARK LOSS
        # ====================================================
        if (
            pose_missing_since is not None
            and now - pose_missing_since
            >= POSE_LOST_RESET_SECONDS
        ):
            turn_direction = "STRAIGHT"
            turn_start_time = None

            turn_candidate = None
            turn_candidate_since = None
            straight_candidate_since = None

            yaw_history.clear()
            pitch_history.clear()
            roll_history.clear()

            if not face_detected:
                head_status = "UNAVAILABLE"

        # ====================================================
        # UNIFIED DRIVER STATE
        # ====================================================
        yawn_active = (
            time.monotonic() < recent_yawn_until
        )

        eye_drowsy = (
            eye_closed_duration >= CLOSED_EYES_SECONDS
        )

        mouth_drowsy = (
            mouth_duration >= PROLONGED_MOUTH_SECONDS
        )

        pose_tracking_recent = pose_valid or (
            pose_missing_since is not None
            and now - pose_missing_since
            < POSE_LOST_RESET_SECONDS
        )

        head_turn_active = (
            turn_direction != "STRAIGHT"
            and turn_start_time is not None
            and pose_tracking_recent
        )

        turn_candidate_active = (
            turn_candidate is not None
            and turn_candidate_since is not None
            and pose_tracking_recent
        )

        head_distracted = (
            head_turn_active
            and (now - turn_start_time) >= DISTRACTED_SECONDS
        )

        if not face_detected:
            if head_distracted:
                driver_state = (
                    f"DISTRACTED {turn_direction}"
                )

            elif head_turn_active:
                driver_state = f"TURN {turn_direction}"

            elif turn_candidate_active:
                driver_state = f"TURNING {turn_candidate}"

            else:
                driver_state = "UNKNOWN"

        else:
            active_states = []

            if eye_drowsy or mouth_drowsy:
                active_states.append("DROWSY")

            if head_distracted:
                active_states.append(
                    f"DISTRACTED {turn_direction}"
                )

            elif head_turn_active:
                active_states.append(
                    f"TURN {turn_direction}"
                )

            elif turn_candidate_active:
                active_states.append(
                    f"TURNING {turn_candidate}"
                )

            if yawn_active:
                active_states.append("YAWN")

            if active_states:
                driver_state = " + ".join(active_states)

            elif (
                left_result is not None
                or right_result is not None
            ):
                driver_state = "ACTIVE"

            elif baseline_yaw is None:
                driver_state = "WAITING CALIBRATION"

            elif not pose_valid and pose_tracking_recent:
                driver_state = "HEAD POSE RECOVERING"

            elif (
                eyes_status == "SKIP - HEAD TURNED"
                or (
                    relative_yaw is not None
                    and abs(relative_yaw)
                    >= EYE_MAX_RELATIVE_YAW - 2.0
                )
            ):
                driver_state = "HEAD TURN MONITORING"

            elif (
                eyes_status == "SKIP - HEAD TILT"
                or head_status == "HEAD TILT - CHECK"
            ):
                driver_state = "HEAD POSE CHECK"

            elif eyes_status == "ROI UNAVAILABLE":
                driver_state = "EYE ROI UNAVAILABLE"

            else:
                driver_state = "UNKNOWN"

        # ====================================================
        # PERFORMANCE
        # ====================================================
        total_ms = (
            time.perf_counter() - loop_start
        ) * 1000.0

        if total_ms > 0:
            loop_times.append(total_ms / 1000.0)
            fps = 1.0 / np.mean(loop_times)

        # ====================================================
        # DISPLAY
        # ====================================================
        draw_label(
            frame,
            f"FPS: {fps:.1f}  V3 | CAM: {active_camera}",
            (10, 24),
            (0, 255, 255),
            0.52,
            2,
        )

        draw_label(
            frame,
            f"MAR: {mar:.2f}  Mouth: {mouth_duration:.1f}s",
            (10, 47),
            (0, 255, 255),
            0.50,
            1,
        )

        draw_label(
            frame,
            f"Eyes: {eyes_status}  "
            f"Closed: {eye_closed_duration:.1f}s",
            (10, 70),
            (255, 255, 255),
            0.45,
            1,
        )

        draw_label(
            frame,
            f"Head: {head_status}",
            (10, 93),
            (255, 180, 0),
            0.48,
            1,
        )

        if head_yaw is not None:
            draw_label(
                frame,
                f"Yaw: {head_yaw:.1f} "
                f"Pitch: {head_pitch:.1f} "
                f"Roll: {head_roll:.1f}",
                (10, 116),
                (255, 255, 255),
                0.45,
                1,
            )

        if relative_yaw is not None:
            draw_label(
                frame,
                f"Relative yaw: {relative_yaw:.1f} "
                f"Turn: {turn_duration:.1f}s",
                (10, 139),
                (255, 255, 255),
                0.45,
                1,
            )

        # State banner
        if "DROWSY" in driver_state:
            state_color = (0, 0, 255)

        elif "DISTRACTED" in driver_state:
            state_color = (0, 100, 255)

        elif "YAWN" in driver_state:
            state_color = (0, 165, 255)

        elif driver_state == "ACTIVE":
            state_color = (0, 255, 0)

        else:
            state_color = (0, 255, 255)

        cv2.rectangle(
            frame,
            (0, original_h - 42),
            (original_w, original_h),
            (0, 0, 0),
            -1,
        )

        draw_label(
            frame,
            f"STATE: {driver_state}",
            (10, original_h - 13),
            state_color,
            0.70,
            2,
        )

        draw_label(
            frame,
            f"Read {read_ms:.0f}ms | "
            f"FaceMesh {mesh_ms:.0f}ms | "
            f"CNN {eye_ms:.0f}ms | "
            f"Pose {head_ms:.0f}ms",
            (10, original_h - 48),
            (255, 255, 255),
            0.42,
            1,
        )

        cv2.imshow(
            "Driver Monitoring System",
            frame,
        )

        key = cv2.waitKey(1) & 0xFF

        # ----------------------------------------------------
        # CALIBRATION
        # ----------------------------------------------------
        if key in (ord("c"), ord("C")):
            enough_samples = (
                len(calibration_yaw_history)
                >= MIN_CALIBRATION_SAMPLES
                and len(calibration_pitch_history)
                >= MIN_CALIBRATION_SAMPLES
                and len(calibration_roll_history)
                >= MIN_CALIBRATION_SAMPLES
            )

            if enough_samples:
                yaw_values = np.asarray(
                    calibration_yaw_history
                )
                pitch_values = np.asarray(
                    calibration_pitch_history
                )
                roll_values = np.asarray(
                    calibration_roll_history
                )

                stable = (
                    abs(float(np.median(yaw_values)))
                    <= CALIBRATION_MAX_RAW_YAW
                    and np.std(yaw_values) <= 8.0
                    and np.std(pitch_values) <= 10.0
                    and np.std(roll_values) <= 10.0
                )

                if stable:
                    baseline_yaw = float(
                        np.median(yaw_values)
                    )
                    baseline_pitch = float(
                        np.median(pitch_values)
                    )
                    baseline_roll = float(
                        np.median(roll_values)
                    )

                    turn_direction = "STRAIGHT"
                    turn_start_time = None
                    turn_candidate = None
                    turn_candidate_since = None
                    straight_candidate_since = None

                    print(
                        f"Calibration complete: "
                        f"yaw={baseline_yaw:.1f}, "
                        f"pitch={baseline_pitch:.1f}, "
                        f"roll={baseline_roll:.1f}"
                    )

                else:
                    print(
                        "Calibration rejected: face the camera straight "
                        "and hold still, then press C again."
                    )

            else:
                print(
                    "Not enough frontal pose samples. Face the camera "
                    "straight, hold still, then press C."
                )

        elif key in (ord("q"), ord("Q")):
            break

finally:
    cap.release()
    cv2.destroyAllWindows()
    face_mesh.close()
    print("Driver monitoring stopped.")
