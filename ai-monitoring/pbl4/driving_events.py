"""Persist event evidence and retry delivery outside the inference worker."""
import os
from queue import Empty, Full, Queue
from threading import Event, Thread
from time import monotonic
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

import cv2

from . import config as cfg


class DrivingEventRecorder:
    def __init__(self):
        self.directory = cfg.BASE_DIR / 'data' / 'driving-events'
        self.directory.mkdir(parents=True, exist_ok=True)
        self.service_key = os.environ['PBL4_SERVICE_TOKEN']
        base = os.environ.get('PBL4_WEB_BASE_URL', 'http://127.0.0.1:5005')
        self.url = base.rstrip('/') + '/api/ai-stream/internal/driving-events'
        self.queue = Queue(maxsize=16)
        self.stopping = Event()
        self.thread = Thread(target=self._run, name='driving-event-recorder', daemon=True)
        self.thread.start()

    def submit(self, frame, captured_at, driver_id, vehicle_plate, session_id, evidence_session=None,
               *, event_type):
        try:
            self.queue.put_nowait((frame.copy(), captured_at, driver_id, vehicle_plate, session_id,
                                    evidence_session, event_type))
            return True
        except Full:
            print('[EVENT] Evidence queue full; waiting for space')
            return False

    def close(self):
        self.stopping.set()
        self.thread.join()

    def _persist(self, item):
        frame, captured_at, driver_id, vehicle_plate, session_id, evidence_session, event_type = item
        success, encoded = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
        if not success:
            raise ValueError('JPEG encoding failed')
        jpeg = encoded.tobytes()
        if len(jpeg) > 1_000_000:
            raise ValueError('JPEG exceeds server limit')

        event_id = uuid4().hex
        boundary = ('pbl4-' + event_id).encode('ascii')
        parts = []
        fields = {'eventId': event_id, 'sessionId': session_id, 'driverId': driver_id,
                  'vehiclePlate': vehicle_plate, 'capturedAt': captured_at.isoformat(),
                  'eventType': event_type}
        if evidence_session is not None:
            fields['evidenceSession'] = evidence_session
        for key, value in fields.items():
            header = f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
            parts.append(b'--' + boundary + b'\r\n' + header.encode() + value.encode() + b'\r\n')
        parts.append(b'--' + boundary + b'\r\n'
                     b'Content-Disposition: form-data; name="image"; filename="evidence.jpg"\r\n'
                     b'Content-Type: image/jpeg\r\n\r\n' + jpeg + b'\r\n')
        parts.append(b'--' + boundary + b'--\r\n')
        pending = self.directory / (event_id + '.pending')
        temporary = pending.with_suffix('.tmp')
        with temporary.open('wb') as handle:
            handle.write(b''.join(parts))
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(pending)

    def _send(self, pending):
        request = Request(self.url, data=pending.read_bytes(), headers={
            'Content-Type': f'multipart/form-data; boundary=pbl4-{pending.stem}',
            'X-PBL4-Service-Key': self.service_key,
        })
        try:
            with urlopen(request, timeout=3) as response:
                ignored = response.status == 204
        except HTTPError as exc:
            if exc.code in (400, 409, 413, 422):
                pending.rename(pending.with_suffix('.rejected'))
                print(f'[EVENT] Web rejected {pending.stem}: HTTP {exc.code}')
                return
            raise
        pending.unlink()
        if ignored:
            print(f'[EVENT] Web ignored unclassified event: {pending.stem}', flush=True)
        else:
            print(f'[EVENT] Saved on web: {pending.stem}', flush=True)

    def _run(self):
        next_delivery = 0.0
        while not self.stopping.is_set() or not self.queue.empty():
            try:
                item = self.queue.get(timeout=0.25)
            except Empty:
                pass
            else:
                try:
                    self._persist(item)
                except (OSError, ValueError, cv2.error) as exc:
                    print(f'[EVENT] Could not save evidence: {exc}')
            if self.stopping.is_set() or monotonic() < next_delivery:
                continue
            try:
                pending = min(self.directory.glob('*.pending'),
                              key=lambda path: (path.stat().st_mtime_ns, path.name), default=None)
                if pending is not None:
                    self._send(pending)
            except (OSError, TimeoutError) as exc:
                print(f'[EVENT] Delivery will retry: {exc}')
                next_delivery = monotonic() + 5
