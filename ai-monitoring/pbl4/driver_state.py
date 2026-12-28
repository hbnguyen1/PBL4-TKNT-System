"""Combine face measurements into the existing V3 driver status."""
from . import config as cfg

def classify_driver(result, head, mouth, now):
    result.yawn_active = now < mouth.recent_yawn_until
    eye_drowsy = result.eye_closed_duration >= cfg.CLOSED_EYES_SECONDS
    pose_tracking_recent = (
        result.pose_valid or result.head_profile_direction is not None
        or (head.pose_missing_since is not None and now - head.pose_missing_since < cfg.POSE_LOST_RESET_SECONDS)
    )
    head_turn_active = head.turn_direction != 'STRAIGHT' and head.turn_start_time is not None and pose_tracking_recent
    turn_candidate_active = head.turn_candidate is not None and head.turn_candidate_since is not None and pose_tracking_recent
    head_distracted = head_turn_active and now - head.turn_start_time >= cfg.DISTRACTED_SECONDS
    unmonitored_distracted = bool(getattr(result, 'unmonitored_distracted', False))
    if not result.face_detected:
        if head_distracted:
            driver_state = f'DISTRACTED {head.turn_direction}'
        elif unmonitored_distracted:
            driver_state = 'DISTRACTED (NO FACE)'
        elif head_turn_active:
            driver_state = f'TURN {head.turn_direction}'
        elif turn_candidate_active:
            driver_state = f'TURNING {head.turn_candidate}'
        else:
            driver_state = 'UNKNOWN'
    else:
        active_states = []
        if eye_drowsy:
            active_states.append('DROWSY')
        if head_distracted:
            active_states.append(f'DISTRACTED {head.turn_direction}')
        elif unmonitored_distracted:
            if result.eyes_status == 'SKIP - HEAD TURNED':
                active_states.append('DISTRACTED GAZE')
            elif result.eyes_status == 'SKIP - HEAD TILT':
                active_states.append('DISTRACTED HEAD TILT')
            else:
                active_states.append('DISTRACTED POSE')
        elif head_turn_active:
            active_states.append(f'TURN {head.turn_direction}')
        elif turn_candidate_active:
            active_states.append(f'TURNING {head.turn_candidate}')
        if result.yawn_active:
            active_states.append('YAWN')
        if now < mouth.break_reminder_until:
            active_states.append('TAKE A BREAK')
        if active_states:
            driver_state = ' + '.join(active_states)
        elif result.left_result is not None or result.right_result is not None:
            driver_state = 'ACTIVE'
        elif head.baseline_yaw is None:
            driver_state = 'WAITING CALIBRATION'
        elif not result.pose_valid and pose_tracking_recent:
            driver_state = 'HEAD POSE RECOVERING'
        elif result.eyes_status == 'SKIP - HEAD TURNED' or (result.relative_yaw is not None and abs(result.relative_yaw) >= cfg.EYE_MAX_RELATIVE_YAW - 2.0):
            driver_state = 'HEAD TURN MONITORING'
        elif result.eyes_status == 'SKIP - HEAD TILT' or result.head_status == 'HEAD TILT - CHECK':
            driver_state = 'HEAD POSE CHECK'
        elif result.eyes_status == 'ROI UNAVAILABLE':
            driver_state = 'EYE ROI UNAVAILABLE'
        else:
            driver_state = 'UNKNOWN'
    return driver_state
