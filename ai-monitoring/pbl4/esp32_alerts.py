"""Send short-lived warning commands off the camera and inference threads."""
from collections import deque
from http.client import HTTPConnection, HTTPException
import json
import threading
from time import monotonic


ALERT_TYPES = frozenset(("phone", "drowsy", "inattentive_gaze", "yawn", "take_a_break"))
SELECTIVE_OUTPUTS = {
    "inattentive_gaze": "audio",
    "yawn": "led",
    "take_a_break": "led_audio",
}
PENDING_LIMIT = 8
ALERT_TTL_SECONDS = 4.5
REQUEST_TIMEOUT_SECONDS = 2.5
CAPABILITY_CACHE_SECONDS = 60.0


class Esp32AlertSender:
    def __init__(self, host, key, *, port=80):
        self.host = host
        self.port = port
        self._key = key
        self._condition = threading.Condition()
        self._pending = deque()
        self._generation = 0
        self._stopping = False
        self._cached_outputs = None
        self._cached_outputs_at = 0.0
        self._worker = threading.Thread(target=self._run, name="ESP32 alerts", daemon=True)
        self._worker.start()

    def submit(self, event, captured_at):
        if event not in ALERT_TYPES:
            raise ValueError("Unknown ESP32 alert type")
        deadline = captured_at + ALERT_TTL_SECONDS
        with self._condition:
            if self._stopping or deadline <= monotonic() or len(self._pending) >= PENDING_LIMIT:
                return False
            self._pending.append((event, deadline, self._generation))
            self._condition.notify()
        return True

    def discard_pending(self):
        with self._condition:
            self._pending.clear()
            self._generation += 1

    def _current(self, deadline, generation):
        with self._condition:
            return not self._stopping and self._generation == generation and monotonic() < deadline

    def _run(self):
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._stopping or self._pending)
                if self._stopping:
                    return
                event, deadline, generation = self._pending.popleft()
            if self._current(deadline, generation):
                self._deliver(event, deadline, generation)

    def _request(self, method, path, *, authenticate=False):
        connection = HTTPConnection(self.host, self.port, timeout=REQUEST_TIMEOUT_SECONDS)
        try:
            headers = {"X-PBL4-Audio-Key": self._key} if authenticate else {}
            connection.request(method, path, headers=headers)
            response = connection.getresponse()
            return response.status, response.read(1024) if method == "GET" else b""
        finally:
            connection.close()

    def _deliver(self, event, deadline, generation):
        try:
            output = SELECTIVE_OUTPUTS.get(event)
            if output is not None:
                now = monotonic()
                outputs = self._cached_outputs if now - self._cached_outputs_at < CAPABILITY_CACHE_SECONDS else None
                if not isinstance(outputs, dict) or event not in outputs:
                    status, body = self._request("GET", "/status")
                    details = json.loads(body) if status == 200 else None
                    outputs = details.get("alert_outputs") if isinstance(details, dict) else None
                    if isinstance(outputs, dict):
                        self._cached_outputs = outputs
                        self._cached_outputs_at = now
                if not isinstance(outputs, dict) or outputs.get(event) != output:
                    print(f"[ESP32 ALERT] {event}: firmware lacks the required {output} output.", flush=True)
                    return
            if not self._current(deadline, generation):
                return
            status, _ = self._request("POST", f"/alert?type={event}", authenticate=True)
        except (OSError, HTTPException, ValueError):
            self._cached_outputs = None
            print(f"[ESP32 ALERT] {event}: request failed.", flush=True)
            return
        if status == 202:
            print(f"[ESP32 ALERT] {event}: accepted by ESP32.", flush=True)
        elif status == 401:
            print(f"[ESP32 ALERT] {event}: verify PBL4_AUDIO_KEY against the firmware.", flush=True)
        else:
            print(f"[ESP32 ALERT] {event}: rejected (HTTP {status}).", flush=True)

    def close(self):
        with self._condition:
            self._stopping = True
            self._pending.clear()
            self._condition.notify_all()
        self._worker.join()
