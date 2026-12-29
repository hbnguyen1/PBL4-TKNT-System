"""OpenCV labels and the monitoring dashboard."""
import cv2

from . import config as cfg

def draw_label(frame, text, position, color=(255, 255, 255), scale=0.58, thickness=2):
    cv2.putText(frame, text, position, cv2.FONT_HERSHEY_SIMPLEX, scale, color, thickness, cv2.LINE_AA)

def draw_eye_boxes(frame, result, *, legend_y=None, show_labels=True):
    right_color = (255, 180, 0) if (legend_y is not None or not show_labels) else (255, 0, 0)
    eyes = (
        ("L", result.left_eye_box, result.left_result, (0, 255, 0)),
        ("R", result.right_eye_box, result.right_result, right_color),
    )
    for side, box, prediction, color in eyes:
        if box is None or (show_labels and prediction is None):
            continue
        x1, y1, x2, y2 = box
        box_color = (0, 0, 255) if (not show_labels and result.eyes_closed is True) else color
        cv2.rectangle(frame, (x1, y1), (x2, y2), box_color, 1 if show_labels else 2)
        if not show_labels:
            continue
        label, confidence = prediction
        position = (x1, max(16, y1 - 4))
        if legend_y is not None:
            # Separate the per-eye percentages when the eye regions are close.
            position = (10, legend_y)
            legend_y += 18
        draw_label(frame, f"{side}: {label} {confidence:.0%}", position, color, 0.42, 1)


def _web_state_badge(result, driver_state):
    if result is not None and result.phone_status == "PHONE USE":
        return "PHONE USE", (0, 0, 255)
    state = (driver_state or "UNKNOWN").strip() or "UNKNOWN"
    if "DROWSY" in state:
        return state, (0, 0, 255)
    if "DISTRACTED" in state:
        return state, (0, 120, 255)
    if "YAWN" in state or "TAKE A BREAK" in state:
        return state, (0, 165, 255)
    if state == "ACTIVE":
        return state, (0, 255, 0)
    return state, (0, 255, 255)


def draw_web_frame(frame, result, driver_state=None):
    """Draw eye boxes, phone boxes, and a compact state badge without numeric telemetry."""
    if result is not None:
        draw_eye_boxes(frame, result, show_labels=False)
        phone_boxes = getattr(result, "phone_boxes", None)
        if not result.phone_qr_pending and phone_boxes:
            for x1, y1, x2, y2 in phone_boxes:
                cv2.rectangle(frame, (x1, y1), (x2, y2), (0, 0, 255), 2)
                draw_label(frame, "PHONE", (x1, max(16, y1 - 4)), (0, 0, 255), 0.48, 1)
    if driver_state is None:
        return
    label, color = _web_state_badge(result, driver_state)
    height, width = frame.shape[:2]
    bar_top = max(0, height - 28)
    cv2.rectangle(frame, (0, bar_top), (width, height), (0, 0, 0), -1)
    text = f"STATE: {label}"
    scale = min(0.52, max(0.32, (width - 20) / max(1, 21 * len(text))))
    draw_label(frame, text, (10, max(18, height - 8)), color, scale, 1)


def draw_preview(frame, fps, result=None, *, state="UNKNOWN"):
    eyes_closed = result.eyes_closed if result is not None else None
    eye_state = "--"
    if eyes_closed is not None:
        eye_state = "CLOSED" if eyes_closed else "OPEN"
    draw_label(frame, f"FPS: {fps:.1f}", (10, 24), (0, 255, 255), 0.52)
    draw_label(frame, f"Eyes: {eye_state}", (10, 47), scale=0.52)
    if result is not None:
        draw_eye_boxes(frame, result, legend_y=68)
    height, width = frame.shape[:2]
    text = f"STATE: {state}"
    color = (0, 255, 255)
    if result is not None and result.head_status == "CALIBRATE - LOOK STRAIGHT":
        text += " | CAL WAIT"
    if (
        result is not None
        and 0.0 < result.mouth_duration < cfg.YAWN_MIN_DURATION
        and "YAWN" not in state
    ):
        text += f" | Yawn {result.mouth_duration:.1f}s"
    if result is not None and result.phone_status:
        text += f" | {result.phone_status}"
        if result.phone_status == "PHONE USE":
            color = (0, 0, 255)
    scale = min(0.52, (width - 20) / (21 * len(text)))
    draw_label(frame, text, (10, height - 12), color, scale, 1)


def draw_dashboard(frame, result, driver_state, fps, active_camera, read_ms, mesh_ms):
    original_h, original_w = frame.shape[:2]
    narrow = original_w < 360
    s_top = 0.40 if narrow else 0.52
    s_sub = 0.36 if narrow else 0.45
    draw_label(frame, f'FPS: {fps:.1f}  V3 | CAM: {active_camera}', (10, 24), (0, 255, 255), s_top, 1 if narrow else 2)
    draw_label(frame, f'Yawn: {result.yawn_label} {result.yawn_confidence:.0%}  {result.mouth_duration:.1f}s', (10, 47), (0, 255, 255), s_sub, 1)
    draw_label(frame, f'Eyes: {result.eyes_status}  Closed: {result.eye_closed_duration:.1f}s', (10, 70), (255, 255, 255), s_sub, 1)
    draw_label(frame, f'Head: {result.head_status}', (10, 93), (255, 180, 0), s_sub, 1)
    if result.head_yaw is not None:
        draw_label(frame, f'Yaw: {result.head_yaw:.1f} Pitch: {result.head_pitch:.1f} Roll: {result.head_roll:.1f}', (10, 116), (255, 255, 255), s_sub, 1)
    if result.relative_yaw is not None:
        draw_label(frame, f'Relative yaw: {result.relative_yaw:.1f}  Turn: {result.turn_duration:.1f}s', (10, 139), (255, 255, 255), s_sub, 1)
    if 'DROWSY' in driver_state:
        state_color = (0, 0, 255)
    elif 'DISTRACTED' in driver_state:
        state_color = (0, 100, 255)
    elif 'YAWN' in driver_state:
        state_color = (0, 165, 255)
    elif driver_state == 'ACTIVE':
        state_color = (0, 255, 0)
    else:
        state_color = (0, 255, 255)
    if result.phone_qr_pending:
        draw_label(frame, "QR OK - move phone out of view", (10, max(14, min(188, original_h - 56))),
                   (0, 255, 255), s_sub, 1)
    cv2.rectangle(frame, (0, original_h - 42), (original_w, original_h), (0, 0, 0), -1)
    draw_label(frame, f'STATE: {driver_state}', (10, original_h - 13), state_color, 0.52 if narrow else 0.7, 2)
    perf_text = (
        f'R:{read_ms:.0f} M:{mesh_ms:.0f} E:{result.eye_ms:.0f} P:{result.head_ms:.0f}'
        if narrow else
        f'Read {read_ms:.0f}ms | FaceMesh {mesh_ms:.0f}ms | Eyes {result.eye_ms:.0f}ms | Pose {result.head_ms:.0f}ms'
    )
    draw_label(frame, perf_text, (10, original_h - 48), (255, 255, 255), 0.36 if narrow else 0.42, 1)
