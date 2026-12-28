import cv2
import mediapipe as mp
import numpy as np
import time
from collections import deque

try:
    import winsound
except ImportError:
    winsound = None

# ============================================================
# CONFIG
# ============================================================
ESP32_IP = "192.168.1.17"
STREAM_URL = f"http://{ESP32_IP}:81/stream"

YAW_START_THRESHOLD = 20.0
YAW_END_THRESHOLD = 15.0
DISTRACTED_SECONDS = 2.0
YAW_SIGN = 1

SMOOTHING_FRAMES = 5
CALIBRATION_FRAMES = 30
MIN_CALIBRATION_SAMPLES = 10

PROCESS_WIDTH = 320

# Face-lost warning
FACE_LOST_TIMEOUT = 1.2

# ============================================================
# FACE LANDMARKS
# ============================================================
LANDMARK_IDS = [1, 152, 33, 263, 61, 291]

FACE_MODEL_POINTS = np.array([
    (0.0, 0.0, 0.0),
    (0.0, 330.0, -65.0),
    (-225.0, -170.0, -135.0),
    (225.0, -170.0, -135.0),
    (-150.0, 150.0, -125.0),
    (150.0, 150.0, -125.0)
], dtype=np.float64)

# ============================================================
# MEDIAPIPE
# ============================================================
mp_face_mesh = mp.solutions.face_mesh

face_mesh = mp_face_mesh.FaceMesh(
    static_image_mode=False,
    max_num_faces=1,
    refine_landmarks=False,
    min_detection_confidence=0.5,
    min_tracking_confidence=0.5
)

# ============================================================
# CAMERA
# ============================================================
cap = cv2.VideoCapture(STREAM_URL)

if not cap.isOpened():
    print("ERROR: Cannot open ESP32-CAM stream.")
    face_mesh.close()
    raise SystemExit(1)

print("ESP32-CAM connected:", STREAM_URL)
print("Look straight and keep your head still.")
print("Press C to calibrate.")
print("Press Q to quit.")

resolution_printed = False

# ============================================================
# FACE-LOST ALERT
# ============================================================
face_missing_since = None
face_lost_alert_active = False

def play_face_lost_alert():
    """Play a system sound once when face loss is confirmed."""
    if winsound is not None:
        try:
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except RuntimeError:
            pass

# ============================================================
# ESTIMATE HEAD POSE
# ============================================================
def estimate_head_pose(frame, landmarks):
    height, width = frame.shape[:2]

    image_points = np.array([
        (
            landmarks[index].x * width,
            landmarks[index].y * height
        )
        for index in LANDMARK_IDS
    ], dtype=np.float64)

    focal_length = float(width)
    center = (width / 2.0, height / 2.0)

    camera_matrix = np.array([
        [focal_length, 0, center[0]],
        [0, focal_length, center[1]],
        [0, 0, 1]
    ], dtype=np.float64)

    distortion = np.zeros((4, 1), dtype=np.float64)

    success, rotation_vector, translation_vector = cv2.solvePnP(
        FACE_MODEL_POINTS,
        image_points,
        camera_matrix,
        distortion,
        flags=cv2.SOLVEPNP_ITERATIVE
    )

    if not success:
        return None

    rotation_matrix, _ = cv2.Rodrigues(rotation_vector)

    pose_matrix = cv2.hconcat((
        rotation_matrix,
        translation_vector
    ))

    projection_matrix = camera_matrix @ pose_matrix

    _, _, _, _, _, _, euler_angles = (
        cv2.decomposeProjectionMatrix(projection_matrix)
    )

    pitch = float(euler_angles[0, 0])
    yaw = float(euler_angles[1, 0])
    roll = float(euler_angles[2, 0])

    return yaw, pitch, roll, image_points

# ============================================================
# STATE AND CALIBRATION BUFFERS
# ============================================================
yaw_history = deque(maxlen=SMOOTHING_FRAMES)
pitch_history = deque(maxlen=SMOOTHING_FRAMES)
roll_history = deque(maxlen=SMOOTHING_FRAMES)

calibration_yaw_history = deque(maxlen=CALIBRATION_FRAMES)
calibration_pitch_history = deque(maxlen=CALIBRATION_FRAMES)
calibration_roll_history = deque(maxlen=CALIBRATION_FRAMES)

frame_time_history = deque(maxlen=20)

baseline_yaw = None
baseline_pitch = None
baseline_roll = None

turn_direction = "STRAIGHT"
turn_start_time = None

fps = 0.0

# ============================================================
# MAIN LOOP
# ============================================================
try:
    while True:
        loop_start = time.perf_counter()

        # ----------------------------------------------------
        # READ CAMERA
        # ----------------------------------------------------
        read_start = time.perf_counter()
        ret, frame = cap.read()
        read_ms = (time.perf_counter() - read_start) * 1000

        if not ret:
            print("\nERROR: Cannot read ESP32-CAM stream.")
            break

        if not resolution_printed:
            height, width = frame.shape[:2]
            print(f"Camera resolution: {width}x{height}")
            resolution_printed = True

        original_height, original_width = frame.shape[:2]

        # ----------------------------------------------------
        # RESIZE INPUT FOR MEDIAPIPE
        # ----------------------------------------------------
        if original_width > PROCESS_WIDTH:
            process_height = int(
                original_height * PROCESS_WIDTH / original_width
            )

            process_frame = cv2.resize(
                frame,
                (PROCESS_WIDTH, process_height),
                interpolation=cv2.INTER_AREA
            )
        else:
            process_frame = frame

        rgb = cv2.cvtColor(
            process_frame,
            cv2.COLOR_BGR2RGB
        )

        # ----------------------------------------------------
        # MEDIAPIPE
        # ----------------------------------------------------
        mesh_start = time.perf_counter()
        results = face_mesh.process(rgb)
        mesh_ms = (time.perf_counter() - mesh_start) * 1000

        status = "NO FACE"
        status_color = (0, 255, 255)

        smooth_yaw = None
        smooth_pitch = None
        smooth_roll = None
        delta_yaw = None
        turn_duration = 0.0
        pose_ms = 0.0

        face_detected = bool(results.multi_face_landmarks)

        # ----------------------------------------------------
        # FACE DETECTED
        # ----------------------------------------------------
        if face_detected:
            # Reset the missing-face timer and alert state.
            if face_lost_alert_active:
                print("Face detected again. Face-lost alert cleared.")

            face_missing_since = None
            face_lost_alert_active = False

            landmarks = results.multi_face_landmarks[0].landmark

            pose_start = time.perf_counter()
            pose = estimate_head_pose(frame, landmarks)
            pose_ms = (time.perf_counter() - pose_start) * 1000

            if pose is not None:
                yaw, pitch, roll, image_points = pose

                yaw_history.append(yaw)
                pitch_history.append(pitch)
                roll_history.append(roll)

                smooth_yaw = float(np.mean(yaw_history))
                smooth_pitch = float(np.mean(pitch_history))
                smooth_roll = float(np.mean(roll_history))

                calibration_yaw_history.append(smooth_yaw)
                calibration_pitch_history.append(smooth_pitch)
                calibration_roll_history.append(smooth_roll)

                # Draw selected facial landmarks.
                for point in image_points:
                    px = int(point[0])
                    py = int(point[1])

                    cv2.circle(
                        frame,
                        (px, py),
                        4,
                        (0, 255, 255),
                        -1
                    )

                # --------------------------------------------
                # BEFORE CALIBRATION
                # --------------------------------------------
                if baseline_yaw is None:
                    status = "LOOK STRAIGHT - PRESS C"
                    status_color = (0, 255, 255)

                # --------------------------------------------
                # AFTER CALIBRATION
                # --------------------------------------------
                else:
                    delta_yaw = (
                        smooth_yaw - baseline_yaw
                    ) * YAW_SIGN

                    if turn_direction == "STRAIGHT":
                        if delta_yaw >= YAW_START_THRESHOLD:
                            turn_direction = "RIGHT"
                            turn_start_time = time.monotonic()

                        elif delta_yaw <= -YAW_START_THRESHOLD:
                            turn_direction = "LEFT"
                            turn_start_time = time.monotonic()

                    elif turn_direction == "RIGHT":
                        if delta_yaw < YAW_END_THRESHOLD:
                            turn_direction = "STRAIGHT"
                            turn_start_time = None

                    elif turn_direction == "LEFT":
                        if delta_yaw > -YAW_END_THRESHOLD:
                            turn_direction = "STRAIGHT"
                            turn_start_time = None

                    if turn_direction == "STRAIGHT":
                        status = "LOOKING STRAIGHT"
                        status_color = (0, 255, 0)

                    else:
                        if turn_start_time is not None:
                            turn_duration = (
                                time.monotonic() - turn_start_time
                            )

                        if turn_duration >= DISTRACTED_SECONDS:
                            status = f"DISTRACTED - TURN {turn_direction}"
                            status_color = (0, 0, 255)
                        else:
                            status = f"TURN {turn_direction}"
                            status_color = (0, 165, 255)

            else:
                status = "HEAD POSE FAILED"
                status_color = (0, 165, 255)

        # ----------------------------------------------------
        # NO FACE DETECTED
        # ----------------------------------------------------
        else:
            # Start timing from the first frame without a face.
            if face_missing_since is None:
                face_missing_since = time.monotonic()

            missing_duration = (
                time.monotonic() - face_missing_since
            )

            yaw_history.clear()
            pitch_history.clear()
            roll_history.clear()

            calibration_yaw_history.clear()
            calibration_pitch_history.clear()
            calibration_roll_history.clear()

            turn_direction = "STRAIGHT"
            turn_start_time = None

            if missing_duration >= FACE_LOST_TIMEOUT:
                status = "ALERT: FACE NOT DETECTED"
                status_color = (0, 0, 255)

                if not face_lost_alert_active:
                    face_lost_alert_active = True
                    print(
                        "ALERT: Face not detected for "
                        f"{missing_duration:.1f} seconds."
                    )
                    play_face_lost_alert()
            else:
                status = "SEARCHING FACE"
                status_color = (0, 255, 255)

        # ----------------------------------------------------
        # FPS
        # ----------------------------------------------------
        total_ms = (time.perf_counter() - loop_start) * 1000

        if total_ms > 0:
            frame_time_history.append(total_ms / 1000.0)
            fps = 1.0 / np.mean(frame_time_history)

        # ----------------------------------------------------
        # DISPLAY ANGLES
        # ----------------------------------------------------
        if smooth_yaw is not None:
            cv2.putText(
                frame,
                f"Yaw: {smooth_yaw:.1f}",
                (10, 30),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.65,
                (255, 255, 255),
                2
            )

            cv2.putText(
                frame,
                f"Pitch: {smooth_pitch:.1f}",
                (10, 58),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.65,
                (255, 255, 255),
                2
            )

            cv2.putText(
                frame,
                f"Roll: {smooth_roll:.1f}",
                (10, 86),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.65,
                (255, 255, 255),
                2
            )

        # ----------------------------------------------------
        # RELATIVE YAW
        # ----------------------------------------------------
        if delta_yaw is not None:
            cv2.putText(
                frame,
                f"Relative yaw: {delta_yaw:.1f}",
                (10, 114),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.65,
                (255, 255, 255),
                2
            )

        # ----------------------------------------------------
        # TURN DURATION
        # ----------------------------------------------------
        cv2.putText(
            frame,
            f"Turn duration: {turn_duration:.1f}s",
            (10, 142),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.65,
            (255, 255, 255),
            2
        )

        # ----------------------------------------------------
        # FACE-MISSING DURATION
        # ----------------------------------------------------
        if face_missing_since is not None:
            missing_duration = (
                time.monotonic() - face_missing_since
            )

            cv2.putText(
                frame,
                f"Face missing: {missing_duration:.1f}s",
                (10, 170),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.6,
                (0, 0, 255) if face_lost_alert_active else (255, 255, 255),
                2
            )

        # ----------------------------------------------------
        # CALIBRATION SAMPLE COUNT
        # ----------------------------------------------------
        if baseline_yaw is None:
            sample_count = len(calibration_yaw_history)

            cv2.putText(
                frame,
                f"Calibration: {sample_count}/{MIN_CALIBRATION_SAMPLES}",
                (10, 198),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                (255, 255, 255),
                2
            )

        # ----------------------------------------------------
        # PERFORMANCE
        # ----------------------------------------------------
        cv2.putText(
            frame,
            f"FPS: {fps:.1f}",
            (10, 225),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.65,
            (0, 255, 255),
            2
        )

        cv2.putText(
            frame,
            f"Read: {read_ms:.1f} ms",
            (10, 252),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            (255, 255, 255),
            1
        )

        cv2.putText(
            frame,
            f"FaceMesh: {mesh_ms:.1f} ms",
            (10, 276),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            (255, 255, 255),
            1
        )

        cv2.putText(
            frame,
            f"Head pose: {pose_ms:.1f} ms",
            (10, 300),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            (255, 255, 255),
            1
        )

        # ----------------------------------------------------
        # STATE
        # ----------------------------------------------------
        cv2.putText(
            frame,
            f"STATE: {status}",
            (10, 335),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.75,
            status_color,
            2
        )

        # Larger red banner for confirmed face loss.
        if face_lost_alert_active:
            cv2.rectangle(
                frame,
                (0, 0),
                (frame.shape[1], 10),
                (0, 0, 255),
                -1
            )

        cv2.imshow(
            "ESP32-CAM Head Pose Test",
            frame
        )

        key = cv2.waitKey(1) & 0xFF

        # ----------------------------------------------------
        # CALIBRATION
        # ----------------------------------------------------
        if key == ord("c") or key == ord("C"):
            if (
                len(calibration_yaw_history) >= MIN_CALIBRATION_SAMPLES
                and len(calibration_pitch_history) >= MIN_CALIBRATION_SAMPLES
                and len(calibration_roll_history) >= MIN_CALIBRATION_SAMPLES
            ):
                baseline_yaw = float(
                    np.mean(calibration_yaw_history)
                )
                baseline_pitch = float(
                    np.mean(calibration_pitch_history)
                )
                baseline_roll = float(
                    np.mean(calibration_roll_history)
                )

                turn_direction = "STRAIGHT"
                turn_start_time = None

                print(
                    f"Calibration complete: "
                    f"yaw={baseline_yaw:.1f}, "
                    f"pitch={baseline_pitch:.1f}, "
                    f"roll={baseline_roll:.1f}"
                )
            else:
                print(
                    "Not enough face samples. "
                    "Keep looking at the camera and try again."
                )

        elif key == ord("q") or key == ord("Q"):
            break

finally:
    cap.release()
    cv2.destroyAllWindows()
    face_mesh.close()
    print("Head pose test stopped.")