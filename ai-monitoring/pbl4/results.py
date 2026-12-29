"""Per-frame measurements shared by the pipeline and the HUD."""
from dataclasses import dataclass, field

@dataclass
class FrameResult:
    face_detected: bool = False
    left_result: tuple[str, float] | None = None
    right_result: tuple[str, float] | None = None
    yawn_label: str = 'no_yawn'
    yawn_confidence: float = 0.0
    yawn_open_mouth_confidence: float = 0.0
    mouth_mar: float | None = None
    head_yaw: float | None = None
    head_pitch: float | None = None
    head_roll: float | None = None
    relative_yaw: float | None = None
    turn_duration: float = 0.0
    eye_ms: float = 0.0
    head_ms: float = 0.0
    mouth_duration: float = 0.0
    eye_closed_duration: float = 0.0
    eyes_closed: bool | None = None
    head_status: str = 'UNAVAILABLE'
    eyes_status: str = 'WAITING'
    pose_valid: bool = False
    head_profile_direction: str | None = None
    head_turn_reliable: bool = False
    eye_tracking_allowed: bool = False
    image_points: object = None
    yawn_active: bool = False
    yawn_confirmed: bool = False
    break_reminder_until: float = 0.0
    phone_qr_pending: bool = False
    left_eye_box: tuple[int, int, int, int] | None = None
    right_eye_box: tuple[int, int, int, int] | None = None
    phone_status: str | None = None
    phone_boxes: list[tuple[int, int, int, int]] = field(default_factory=list)
    unmonitored_duration: float = 0.0
    unmonitored_distracted: bool = False
    distracted_since: float | None = None
