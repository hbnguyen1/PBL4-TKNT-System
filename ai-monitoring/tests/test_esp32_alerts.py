import unittest
from unittest.mock import call, patch

from pbl4 import esp32_alerts


class Esp32AlertTests(unittest.TestCase):
    def setUp(self):
        self.sender = esp32_alerts.Esp32AlertSender("127.0.0.1", "test-key")
        self.addCleanup(self.sender.close)
        self.deadline = esp32_alerts.monotonic() + 10

    def test_alert_post_uses_the_firmware_authentication_header(self):
        with patch.object(esp32_alerts, "HTTPConnection") as connect:
            connect.return_value.getresponse.return_value.status = 202
            self.sender._deliver("phone", self.deadline, 0)
            self.sender._deliver("drowsy", self.deadline, 0)
        self.assertEqual(connect.call_args.args, ("127.0.0.1", 80))
        self.assertEqual(connect.return_value.request.call_args_list, [
            call("POST", "/alert?type=phone", headers={"X-PBL4-Audio-Key": "test-key"}),
            call("POST", "/alert?type=drowsy", headers={"X-PBL4-Audio-Key": "test-key"}),
        ])

    def test_turn_and_yawn_require_the_matching_firmware_outputs(self):
        for event, output in (("inattentive_gaze", "audio"), ("yawn", "led"), ("take_a_break", "led_audio")):
            with self.subTest(event=event), patch.object(self.sender, "_request") as request:
                request.return_value = (200, b'{"device":"ESP32-CAM"}')
                self.sender._deliver(event, self.deadline, 0)
                request.assert_called_once_with("GET", "/status")
                request.reset_mock()
                body = f'{{"alert_outputs":{{"{event}":"{output}"}}}}'.encode()
                request.side_effect = [(200, body), (202, b"")]
                self.sender._deliver(event, self.deadline, 0)
                self.assertEqual(request.call_args_list, [
                    call("GET", "/status"),
                    call("POST", f"/alert?type={event}", authenticate=True),
                ])

    def test_stale_alerts_and_invalidated_pending_alerts_are_dropped(self):
        self.assertFalse(self.sender.submit("phone", esp32_alerts.monotonic() - 5))

        def invalidate_during_status(*args, **kwargs):
            self.sender.discard_pending()
            return 200, b'{"alert_outputs":{"yawn":"led"}}'

        with patch.object(self.sender, "_request", side_effect=invalidate_during_status) as request:
            self.sender._deliver("yawn", self.deadline, 0)
        request.assert_called_once_with("GET", "/status")

    def test_selective_outputs_cache_avoids_repeated_status_requests(self):
        body = b'{"alert_outputs":{"inattentive_gaze":"audio","yawn":"led","take_a_break":"led_audio"}}'
        with patch.object(self.sender, "_request", side_effect=[
            (200, body), (202, b""), (202, b""), (202, b""),
        ]) as request:
            self.sender._deliver("yawn", self.deadline, 0)
            self.sender._deliver("inattentive_gaze", self.deadline, 0)
            self.sender._deliver("take_a_break", self.deadline, 0)
        self.assertEqual(request.call_args_list, [
            call("GET", "/status"),
            call("POST", "/alert?type=yawn", authenticate=True),
            call("POST", "/alert?type=inattentive_gaze", authenticate=True),
            call("POST", "/alert?type=take_a_break", authenticate=True),
        ])
