"""Local nonblocking driver alerts on Windows."""
from . import config as cfg


def play_head_turn_alarm():
    """Play the Windows attention sound without blocking inference."""
    try:
        import winsound
    except ImportError:
        return

    try:
        winsound.PlaySound("SystemExclamation", winsound.SND_ALIAS | winsound.SND_ASYNC)
    except RuntimeError:
        print("[ALERT] Could not play the head-turn alarm.", flush=True)


def play_drowsy_alarm():
    """Play one urgent warning without blocking AI or web streaming."""
    try:
        import winsound
    except ImportError:
        print("[ALERT] Drowsiness alarm audio unavailable on this platform.", flush=True)
        return

    try:
        winsound.PlaySound(str(cfg.BASE_DIR / "alarm.wav"),
                           winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
    except RuntimeError:
        try:
            winsound.PlaySound("SystemExclamation", winsound.SND_ALIAS | winsound.SND_ASYNC)
        except RuntimeError:
            print("[ALERT] Could not play the drowsiness alarm.", flush=True)
