"""Head geometry, calibration, turn confirmation and tracking-loss grace period."""
import time
from collections import deque
import cv2
import numpy as np
from . import config as cfg

HEAD_LANDMARK_IDS = [1, 152, 33, 263, 61, 291]
MESH_RIGID_IDS = (10, 168, 2, 33, 263, 133, 362, 234, 454)
MIN_EYE_WIDTH_RATIO = 0.60
MIN_MESH_EYE_WIDTH_RATIO = 0.32
MAX_RELATIVE_REPROJECTION_ERROR = 0.16
FACE_MODEL_POINTS = np.array(
    [
        # Camera X points right, Y points down and Z points away from the lens.
        # The nose tip is closer to the camera than the other model points.
        (0.0, 0.0, 0.0),
        (0.0, 330.0, 65.0),
        (-225.0, -170.0, 135.0),
        (225.0, -170.0, 135.0),
        (-150.0, 150.0, 125.0),
        (150.0, 150.0, 125.0),
    ],
    dtype=np.float64,
)

def wrap_angle(angle):
    """Wrap an angle to [-180, 180)."""
    return (float(angle) + 180.0) % 360.0 - 180.0

def angle_difference(angle, baseline):
    """Smallest signed angular difference, accounting for wraparound."""
    return wrap_angle(float(angle) - float(baseline))

def _has_rigid_mesh_depth(landmarks):
    if len(landmarks) <= max(MESH_RIGID_IDS):
        return False
    depths = []
    for index in MESH_RIGID_IDS:
        point = landmarks[index]
        if point is None or not hasattr(point, "z"):
            return False
        if not (np.isfinite(point.x) and np.isfinite(point.y) and np.isfinite(point.z)):
            return False
        depths.append(abs(float(point.z)))
    return max(depths) > 1e-6


def _estimate_rigid_mesh_pose(width, height, landmarks):
    """Estimate yaw/pitch/roll from rigid upper-skull 3D landmarks (immune to chin/jaw motion)."""
    def pt(index):
        lm = landmarks[index]
        return np.array([lm.x * width, lm.y * height, lm.z * width], dtype=np.float64)

    p10, p168, p2 = pt(10), pt(168), pt(2)
    p33, p263 = pt(33), pt(263)
    p133, p362 = pt(133), pt(362)
    p234, p454 = pt(234), pt(454)

    eye_span = np.linalg.norm(p263[:2] - p33[:2])
    eye_widths = (np.linalg.norm(p133[:2] - p33[:2]), np.linalg.norm(p263[:2] - p362[:2]))
    if eye_span <= 0 or min(eye_widths) <= MIN_MESH_EYE_WIDTH_RATIO * max(eye_widths):
        return None

    horiz = (p263 - p33) + 0.5 * (p362 - p133) + 0.5 * (p454 - p234)
    horiz_norm = np.linalg.norm(horiz)
    if horiz_norm <= 1e-6:
        return None
    x_axis = horiz / horiz_norm

    vert = p2 - p10
    vert_orth = vert - np.dot(vert, x_axis) * x_axis
    vert_norm = np.linalg.norm(vert_orth)
    if vert_norm <= 1e-6:
        return None
    y_axis = vert_orth / vert_norm

    z_axis = np.cross(x_axis, y_axis)
    z_norm = np.linalg.norm(z_axis)
    if z_norm <= 1e-6:
        return None
    z_axis /= z_norm
    if z_axis[2] <= 0 or y_axis[1] <= 0:
        return None

    fwd = -z_axis
    yaw = wrap_angle(np.degrees(np.arctan2(fwd[0], -fwd[2])))
    pitch = wrap_angle(np.degrees(np.arcsin(np.clip(-fwd[1], -1.0, 1.0))))
    roll = wrap_angle(np.degrees(np.arctan2(x_axis[1], x_axis[0])))
    if not np.all(np.isfinite([yaw, pitch, roll])):
        return None
    image_points = np.array([p[:2] for p in (p2, p10, p168, p33, p263, p234, p454)], dtype=np.float64)
    return (yaw, pitch, roll, image_points)


def estimate_head_pose(frame, landmarks):
    height, width = frame.shape[:2]
    if width <= 0 or height <= 0:
        return None
    if _has_rigid_mesh_depth(landmarks):
        return _estimate_rigid_mesh_pose(width, height, landmarks)
    points = np.array(
        [(landmarks[index].x * width, landmarks[index].y * height)
         for index in (*HEAD_LANDMARK_IDS, 133, 362)],
        dtype=np.float64,
    )
    if not np.isfinite(points).all():
        return None
    image_points = points[:len(HEAD_LANDMARK_IDS)]
    eye_span = np.linalg.norm(points[3] - points[2])
    eye_widths = (np.linalg.norm(points[6] - points[2]), np.linalg.norm(points[3] - points[7]))
    # FaceMesh may estimate the hidden eye on the wrong side at full profile.
    if eye_span <= 0 or min(eye_widths) <= MIN_EYE_WIDTH_RATIO * max(eye_widths):
        return None
    focal_length = float(width)
    center = (width / 2.0, height / 2.0)
    camera_matrix = np.array([[focal_length, 0, center[0]], [0, focal_length, center[1]], [0, 0, 1]], dtype=np.float64)
    distortion = np.zeros((4, 1), dtype=np.float64)
    try:
        success, rotation_vector, translation_vector = cv2.solvePnP(
            FACE_MODEL_POINTS, image_points, camera_matrix, distortion,
            flags=cv2.SOLVEPNP_SQPNP,
        )
        if not success:
            return None
        rotation_matrix, _ = cv2.Rodrigues(rotation_vector)
        depths = FACE_MODEL_POINTS @ rotation_matrix[2] + translation_vector[2, 0]
        # Exclude points behind the camera and upside-down/back-facing fits.
        if (not np.isfinite(depths).all() or np.any(depths <= 0)
                or rotation_matrix[1, 1] <= 0 or rotation_matrix[2, 2] <= 0):
            return None
        projected, _ = cv2.projectPoints(
            FACE_MODEL_POINTS, rotation_vector, translation_vector, camera_matrix, distortion,
        )
        residual = (projected.reshape(-1, 2) - image_points) / eye_span
        error = np.sqrt(np.mean(np.sum(residual**2, axis=1)))
        if not np.isfinite(error) or error > MAX_RELATIVE_REPROJECTION_ERROR:
            return None
        angles, _, _, _, _, _ = cv2.RQDecomp3x3(rotation_matrix)
        pitch = wrap_angle(angles[0])
        yaw = wrap_angle(-angles[1])  # Positive yaw points toward image-right.
        roll = wrap_angle(angles[2])
        if not np.all(np.isfinite([yaw, pitch, roll])):
            return None
        return (yaw, pitch, roll, image_points)
    except cv2.error:
        return None

class HeadPoseMonitor:
    """Own the pose baseline and temporal state, independent of other features."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.yaw_history = deque(maxlen=cfg.SMOOTHING_FRAMES)
        self.pitch_history = deque(maxlen=cfg.SMOOTHING_FRAMES)
        self.roll_history = deque(maxlen=cfg.SMOOTHING_FRAMES)
        self.calibration_yaw_history = deque(maxlen=cfg.CALIBRATION_FRAMES)
        self.calibration_pitch_history = deque(maxlen=cfg.CALIBRATION_FRAMES)
        self.calibration_roll_history = deque(maxlen=cfg.CALIBRATION_FRAMES)
        self.auto_cal_samples = deque()
        self.auto_calibrated = False
        self.baseline_yaw = None
        self.baseline_pitch = None
        self.baseline_roll = None
        self._reset_turn_state()
        self.pose_missing_since = None
        self.last_observation_at = None

    def _reset_turn_state(self):
        self.turn_direction = 'STRAIGHT'
        self.turn_start_time = None
        self.turn_candidate = None
        self.turn_candidate_since = None
        self.straight_candidate_since = None

    def update_turn_state(self, relative_yaw, now):
        """Debounced left/right detection with hysteresis to prevent flickering."""
        candidate = None
        if relative_yaw >= cfg.YAW_START_THRESHOLD:
            candidate = 'RIGHT'
        elif relative_yaw <= -cfg.YAW_START_THRESHOLD:
            candidate = 'LEFT'
        still_turned = (relative_yaw > cfg.YAW_END_THRESHOLD if self.turn_direction == 'RIGHT'
                        else relative_yaw < -cfg.YAW_END_THRESHOLD)
        self._update_direction(candidate, still_turned, now)

    def _update_direction(self, candidate, still_turned, now):
        if self.turn_direction == 'STRAIGHT':
            if candidate is None:
                self.turn_candidate = None
                self.turn_candidate_since = None
            elif candidate != self.turn_candidate:
                self.turn_candidate = candidate
                self.turn_candidate_since = now
            elif self.turn_candidate_since is not None and now - self.turn_candidate_since >= cfg.TURN_CONFIRM_SECONDS:
                self.turn_direction = candidate
                self.turn_start_time = now
                self.turn_candidate = None
                self.turn_candidate_since = None
                self.straight_candidate_since = None
        else:
            if not still_turned:
                if self.straight_candidate_since is None:
                    self.straight_candidate_since = now
                elif now - self.straight_candidate_since >= cfg.STRAIGHT_CONFIRM_SECONDS:
                    self.turn_direction = 'STRAIGHT'
                    self.turn_start_time = None
                    self.turn_candidate = None
                    self.turn_candidate_since = None
                    self.straight_candidate_since = None
            else:
                self.straight_candidate_since = None

    def _record_observation(self, result, now):
        # A camera stall can leave no intermediate samples to mark as missing.
        if self.last_observation_at is not None and now - self.last_observation_at >= cfg.POSE_LOST_RESET_SECONDS:
            self.expire_missing(result, now, since=self.last_observation_at)
        self.last_observation_at = now
        self.pose_missing_since = None

    def _describe_turn(self, result, now):
        if self.turn_start_time is not None:
            result.turn_duration = max(0.0, now - self.turn_start_time)
            if result.turn_duration >= cfg.DISTRACTED_SECONDS:
                result.head_status = f'DISTRACTED - {self.turn_direction}'
            else:
                result.head_status = f'TURN {self.turn_direction}'
        elif self.turn_candidate is not None:
            result.head_status = f'TURNING {self.turn_candidate}'

    def update_profile(self, direction, result, now):
        """Consume a side-view observation without claiming a measured yaw or eye landmarks."""
        if self.baseline_yaw is None:
            return
        self._record_observation(result, now)
        self.yaw_history.clear()
        self.pitch_history.clear()
        self.roll_history.clear()
        candidate = None if direction == 'STRAIGHT' else direction
        self._update_direction(candidate, candidate == self.turn_direction, now)
        result.head_profile_direction = direction
        result.head_turn_reliable = candidate == self.turn_direction
        self._describe_turn(result, now)

    def update(self, frame, landmarks, result, now, *, profile=None, rgb=None, allow_auto_calibrate=False):
        head_start = time.perf_counter()
        pose = estimate_head_pose(frame, landmarks) if landmarks is not None else None
        if profile is not None:
            direction, defer_pose = profile.observe(rgb, landmarks, pose, now)
            if direction is not None:
                self.update_profile(direction, result, now)
                result.head_ms = (time.perf_counter() - head_start) * 1000.0
                return
            if defer_pose:
                pose = None
        result.head_ms = (time.perf_counter() - head_start) * 1000.0
        if pose is not None:
            self._record_observation(result, now)
            raw_yaw, raw_pitch, raw_roll, result.image_points = pose
            self.yaw_history.append(raw_yaw)
            self.pitch_history.append(raw_pitch)
            self.roll_history.append(raw_roll)
            result.head_yaw = float(np.median(np.asarray(self.yaw_history)))
            result.head_pitch = float(np.median(np.asarray(self.pitch_history)))
            result.head_roll = float(np.median(np.asarray(self.roll_history)))
            result.pose_valid = True
            for point in result.image_points:
                cv2.circle(frame, (int(point[0]), int(point[1])), 2, (255, 255, 0), -1)
            if abs(raw_yaw) <= cfg.CALIBRATION_MAX_RAW_YAW:
                self.calibration_yaw_history.append(result.head_yaw)
                self.calibration_pitch_history.append(result.head_pitch)
                self.calibration_roll_history.append(result.head_roll)
            if self.baseline_yaw is None and cfg.AUTO_CALIBRATION_ENABLED:
                if allow_auto_calibrate and abs(raw_yaw) <= cfg.AUTO_CALIBRATION_MAX_RAW_YAW:
                    self.auto_cal_samples.append((now, raw_yaw, raw_pitch, raw_roll))
                    cutoff = now - cfg.AUTO_CALIBRATION_WINDOW_SECONDS
                    while self.auto_cal_samples and self.auto_cal_samples[0][0] < cutoff:
                        self.auto_cal_samples.popleft()
                    self.try_auto_calibrate(now)
                else:
                    self.auto_cal_samples.clear()
            if self.baseline_yaw is None:
                result.head_status = 'CALIBRATE - LOOK STRAIGHT'
                result.eye_tracking_allowed = abs(result.head_yaw) <= cfg.EYE_MAX_RAW_YAW_BEFORE_CALIBRATION
            else:
                result.relative_yaw = angle_difference(result.head_yaw, self.baseline_yaw) * cfg.YAW_SIGN
                relative_pitch = angle_difference(result.head_pitch, self.baseline_pitch)
                relative_roll = angle_difference(result.head_roll, self.baseline_roll)
                pose_orientation_valid = (
                    abs(relative_pitch) <= cfg.MAX_RELATIVE_PITCH_FOR_TURN
                    and abs(relative_roll) <= cfg.MAX_RELATIVE_ROLL_FOR_TURN
                )
                raw_relative_yaw = angle_difference(raw_yaw, self.baseline_yaw) * cfg.YAW_SIGN
                turn_yaw = result.relative_yaw
                if (self.turn_direction == 'STRAIGHT'
                        and (abs(raw_relative_yaw) < cfg.YAW_START_THRESHOLD or raw_relative_yaw * turn_yaw <= 0)):
                    # A median can still point sideways after the current frame returns to center.
                    turn_yaw = 0.0
                self.update_turn_state(turn_yaw, now)
                if self.turn_direction != 'STRAIGHT':
                    direction_sign = 1 if self.turn_direction == 'RIGHT' else -1
                    result.head_turn_reliable = (
                        self.straight_candidate_since is None
                        and raw_relative_yaw * direction_sign > cfg.YAW_END_THRESHOLD
                    )
                result.head_status = 'LOOKING STRAIGHT' if pose_orientation_valid else 'HEAD TILT - CHECK'
                self._describe_turn(result, now)
                result.eye_tracking_allowed = (
                    abs(result.relative_yaw) <= cfg.EYE_MAX_RELATIVE_YAW
                    and abs(relative_pitch) <= cfg.EYE_MAX_RELATIVE_PITCH
                    and abs(relative_roll) <= cfg.EYE_MAX_RELATIVE_ROLL
                )
        else:
            result.head_status = 'POSE UNAVAILABLE' if result.face_detected else 'UNAVAILABLE'
            self.mark_missing(now)

    def mark_missing(self, now):
        if self.pose_missing_since is None:
            self.pose_missing_since = now
        self.yaw_history.clear()
        self.pitch_history.clear()
        self.roll_history.clear()

    def expire_missing(self, result, now, *, since=None):
        missing_since = self.pose_missing_since if since is None else since
        if missing_since is not None and now - missing_since >= cfg.POSE_LOST_RESET_SECONDS:
            self._reset_turn_state()
            self.yaw_history.clear()
            self.pitch_history.clear()
            self.roll_history.clear()
            self.auto_cal_samples.clear()
            if not result.face_detected:
                result.head_status = 'UNAVAILABLE'

    def _apply_baseline(self, yaw, pitch, roll, *, automatic=False):
        self.baseline_yaw = float(yaw)
        self.baseline_pitch = float(pitch)
        self.baseline_roll = float(roll)
        self.auto_calibrated = automatic
        self.auto_cal_samples.clear()
        self._reset_turn_state()

    def reset_calibration(self):
        """Clear the current pose baseline so manual or automatic calibration can re-acquire it."""
        self.baseline_yaw = None
        self.baseline_pitch = None
        self.baseline_roll = None
        self.calibration_yaw_history.clear()
        self.calibration_pitch_history.clear()
        self.calibration_roll_history.clear()
        self.auto_cal_samples.clear()
        self.auto_calibrated = False
        self._reset_turn_state()

    def try_auto_calibrate(self, now):
        """Lock baseline automatically after steady frontal samples over a short window."""
        if not cfg.AUTO_CALIBRATION_ENABLED or self.baseline_yaw is not None:
            return False
        cutoff = now - cfg.AUTO_CALIBRATION_WINDOW_SECONDS
        while self.auto_cal_samples and self.auto_cal_samples[0][0] < cutoff:
            self.auto_cal_samples.popleft()
        if len(self.auto_cal_samples) < cfg.AUTO_CALIBRATION_MIN_SAMPLES:
            return False
        if self.auto_cal_samples[-1][0] - self.auto_cal_samples[0][0] < cfg.AUTO_CALIBRATION_MIN_SECONDS:
            return False
        yaw_values = np.asarray([sample[1] for sample in self.auto_cal_samples])
        pitch_values = np.asarray([sample[2] for sample in self.auto_cal_samples])
        roll_values = np.asarray([sample[3] for sample in self.auto_cal_samples])
        baseline_yaw = float(np.median(yaw_values))
        stable = (
            abs(baseline_yaw) <= cfg.AUTO_CALIBRATION_MAX_RAW_YAW
            and np.std(yaw_values) <= cfg.AUTO_CALIBRATION_MAX_STD_YAW
            and np.std(pitch_values) <= cfg.AUTO_CALIBRATION_MAX_STD_PITCH
            and np.std(roll_values) <= cfg.AUTO_CALIBRATION_MAX_STD_ROLL
        )
        if not stable:
            return False
        self._apply_baseline(baseline_yaw, float(np.median(pitch_values)), float(np.median(roll_values)), automatic=True)
        print(f'[CALIBRATION] Auto-calibrated: yaw={self.baseline_yaw:.1f}, pitch={self.baseline_pitch:.1f}, roll={self.baseline_roll:.1f}')
        return True

    def calibrate(self):
        enough_samples = (
            len(self.calibration_yaw_history) >= cfg.MIN_CALIBRATION_SAMPLES
            and len(self.calibration_pitch_history) >= cfg.MIN_CALIBRATION_SAMPLES
            and len(self.calibration_roll_history) >= cfg.MIN_CALIBRATION_SAMPLES
        )
        if enough_samples:
            yaw_values = np.asarray(self.calibration_yaw_history)
            pitch_values = np.asarray(self.calibration_pitch_history)
            roll_values = np.asarray(self.calibration_roll_history)
            stable = (
                abs(float(np.median(yaw_values))) <= cfg.CALIBRATION_MAX_RAW_YAW
                and np.std(yaw_values) <= 8.0
                and np.std(pitch_values) <= 10.0
                and np.std(roll_values) <= 10.0
            )
            if stable:
                self._apply_baseline(np.median(yaw_values), np.median(pitch_values), np.median(roll_values), automatic=False)
                print(f'Calibration complete: yaw={self.baseline_yaw:.1f}, pitch={self.baseline_pitch:.1f}, roll={self.baseline_roll:.1f}')
                return True
            else:
                print('Calibration rejected: face the camera straight and hold still, then press C again. Do not calibrate while looking sideways.')
        else:
            print('Not enough frontal pose samples. Face the camera straight, hold still for a few seconds, then press C.')
        return False
