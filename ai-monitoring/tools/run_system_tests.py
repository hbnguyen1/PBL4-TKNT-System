"""Run all PBL4 automated checks: Python unit/E2E, .NET Web+MySQL xUnit, and live cross-process integration."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from http.cookiejar import CookieJar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch
from urllib.request import HTTPCookieProcessor, Request, build_opener

AI_ROOT = Path(__file__).resolve().parents[1]
WEB_ROOT = (
    Path(os.environ["PBL4_WEB_ROOT"])
    if os.environ.get("PBL4_WEB_ROOT")
    else (AI_ROOT.parent if (AI_ROOT.parent / "Driver_Manager_Web").is_dir() else Path(r"D:\Data\STD\Github\PBL4-2"))
)
WEB_PROJECT = WEB_ROOT / "Driver_Manager_Web"
WEB_DLL = WEB_PROJECT / "bin" / "Debug" / "net10.0" / "Driver_Manager_Web.dll"
WEB_TEST_CSPROJ = WEB_ROOT / "Driver_Manager_Web.Tests" / "Driver_Manager_Web.Tests.csproj"
BCRYPT_DLL = WEB_PROJECT / "bin" / "Debug" / "net10.0" / "BCrypt.Net-Next.dll"


def find_mysql_exe() -> str | None:
    for candidate in (
        shutil.which("mysql"),
        r"d:\apps\xampp\mysql\bin\mysql.exe",
        r"C:\xampp\mysql\bin\mysql.exe",
        r"C:\Program Files\MySQL\MySQL Server 8.0\bin\mysql.exe",
    ):
        if candidate and Path(candidate).is_file():
            return str(candidate)
    return None


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def run_step(title: str, cmd: list[str], cwd: Path) -> None:
    print(f"\n=== {title} ===", flush=True)
    res = subprocess.run(cmd, cwd=str(cwd))
    if res.returncode != 0:
        raise RuntimeError(f"Stage failed ({res.returncode}): {title}")


def run_mysql(mysql_exe: str, sql: str) -> str:
    res = subprocess.run(
        [mysql_exe, "-h", "127.0.0.1", "-u", "root", "driverwebdb", "-N", "-e", sql],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        raise RuntimeError(f"MySQL command failed: {res.stderr.strip()}")
    return res.stdout


def hash_password_via_dotnet(password: str) -> str:
    script = f'printfn "%s" (BCrypt.Net.BCrypt.HashPassword("{password}"));; #quit;;\n'
    res = subprocess.run(
        ["dotnet", "fsi", "--nologo", f"-r:{BCRYPT_DLL}"],
        input=script,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if res.returncode != 0:
        raise RuntimeError(f"dotnet fsi failed: {res.stderr}")
    for line in res.stdout.splitlines():
        candidate = line.strip().lstrip(">").strip()
        if candidate.startswith("$2"):
            return candidate
    raise RuntimeError(f"Could not extract BCrypt hash from dotnet fsi output:\n{res.stdout}")


def run_live_cross_process_stage() -> None:
    print("\n=== STAGE 3: Live Cross-Process E2E (Python AI <-> Kestrel Web <-> MySQL <-> FastAPI <-> ESP32) ===", flush=True)
    mysql_exe = find_mysql_exe()
    if not mysql_exe:
        raise RuntimeError("mysql.exe not found; cannot execute Stage 3 live Web+MySQL bridge test")
    if not WEB_DLL.is_file():
        raise RuntimeError(f"Compiled Web DLL not found: {WEB_DLL}")

    if str(AI_ROOT) not in sys.path:
        sys.path.insert(0, str(AI_ROOT))

    import numpy as np
    from pbl4 import config as cfg
    from pbl4.driver_validation import validate_driver
    from pbl4.driving_events import DrivingEventRecorder
    from pbl4.esp32_alerts import Esp32AlertSender
    from pbl4.streaming import StreamHub, StreamServer

    driver_id = "TX-999003"
    admin_id = "AD-99"
    plate = "99Z-99903"
    driver_user = "e2e_driver_999003"
    admin_user = "e2e_admin_99"
    driver_pass = "Pbl4DrvPass!" + secrets.token_hex(4)
    admin_pass = "Pbl4AdmPass!" + secrets.token_hex(4)
    driver_hash = hash_password_via_dotnet(driver_pass)
    admin_hash = hash_password_via_dotnet(admin_pass)

    service_key = "svc_" + secrets.token_hex(16)
    stream_key = "strm_" + secrets.token_hex(16)
    audio_key = "aud_" + secrets.token_hex(16)
    web_port = free_port()
    stream_port = free_port()
    web_url = f"http://127.0.0.1:{web_port}"

    esp_alerts: list[str] = []
    esp_done = threading.Event()
    esp_lock = threading.Lock()

    class MockEsp32Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == "/status":
                body = json.dumps({
                    "device": "ESP32-CAM",
                    "alert": "normal",
                    "alert_outputs": {
                        "phone": "led_audio",
                        "drowsy": "led_audio",
                        "inattentive_gaze": "audio",
                        "yawn": "led",
                    },
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            if self.path.startswith("/alert?type=") and self.headers.get("X-PBL4-Audio-Key") == audio_key:
                kind = self.path.split("type=", 1)[1].split("&", 1)[0]
                with esp_lock:
                    esp_alerts.append(kind)
                    if {"drowsy", "yawn", "inattentive_gaze", "phone"} <= set(esp_alerts):
                        esp_done.set()
                self.send_response(202)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"accepted":true}')
                return
            self.send_response(401)
            self.end_headers()

    esp_srv = ThreadingHTTPServer(("127.0.0.1", 0), MockEsp32Handler)
    esp_thread = threading.Thread(target=esp_srv.serve_forever, daemon=True)
    esp_thread.start()

    cal_event = threading.Event()
    hub = StreamHub(jpeg_quality=75, max_fps=30, max_frame_age=5.0)
    stream_srv = StreamServer(
        hub, host="127.0.0.1", port=stream_port, api_key=stream_key,
        trigger_calibrate=lambda sid=None: (cal_event.set(), True)[1],
    )
    stream_srv.start()

    kestrel_proc = None
    alerts_sender = None
    recorder = None
    tmp_dir = tempfile.TemporaryDirectory()
    local_now = datetime.now(timezone.utc) + timedelta(hours=7)

    cleanup_sql = f"""
        DELETE sp FROM salarypayments sp
        INNER JOIN salarystructures ss ON ss.id = sp.salary_id
        WHERE ss.driver_id = '{driver_id}';
        DELETE FROM salarystructures WHERE driver_id = '{driver_id}';
        DELETE FROM demeritpoints WHERE driver_id = '{driver_id}';
        DELETE FROM ai_driving_events WHERE driver_id = '{driver_id}' OR vehicle_plate = '{plate}';
        DELETE FROM vehicles WHERE license_plate = '{plate}' OR driver_id = '{driver_id}';
        DELETE FROM drivers WHERE id = '{driver_id}';
        DELETE FROM accounts WHERE id IN ('{driver_id}', '{admin_id}');
    """

    try:
        run_mysql(mysql_exe, cleanup_sql)
        seed_sql = f"""
            INSERT INTO accounts (id, username, password_hash) VALUES
                ('{admin_id}', '{admin_user}', '{admin_hash}'),
                ('{driver_id}', '{driver_user}', '{driver_hash}');
            INSERT INTO drivers (id, full_name, phone, license_type, is_suspended)
            VALUES ('{driver_id}', 'Cross Process E2E Driver', '0900000999', 'B2', 0);
            INSERT INTO vehicles (license_plate, vehicle_name, route, device_info, driver_id)
            VALUES ('{plate}', 'Xe E2E CrossProcess', 'Tuyen E2E', 'ESP32-E2E', '{driver_id}');
            INSERT INTO salarystructures (driver_id, period_month, period_year, base_salary, route_allowance, bonus, penalty)
            VALUES ('{driver_id}', {local_now.month}, {local_now.year}, 10000000.00, 500000.00, 0.00, 0.00);
            INSERT INTO salarypayments (salary_id, payment_status) VALUES (LAST_INSERT_ID(), 'Chưa thanh toán');
        """
        run_mysql(mysql_exe, seed_sql)

        env = os.environ.copy()
        env["ASPNETCORE_ENVIRONMENT"] = "Development"
        env["AiStream__ServiceKey"] = service_key
        env["AiStream__StreamKey"] = stream_key
        env["AiStream__BaseUrl"] = f"http://127.0.0.1:{stream_port}/"
        env["ConnectionStrings__DefaultConnection"] = (
            "Server=127.0.0.1;Port=3306;Database=driverwebdb;User=root;Password=;CharSet=utf8mb4;"
        )
        kestrel_proc = subprocess.Popen(
            ["dotnet", "exec", str(WEB_DLL), "--urls", web_url],
            cwd=str(WEB_PROJECT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

        opener = build_opener(HTTPCookieProcessor(CookieJar()))
        deadline = time.monotonic() + 20.0
        ready = False
        while time.monotonic() < deadline:
            if kestrel_proc.poll() is not None:
                out = kestrel_proc.stdout.read() if kestrel_proc.stdout else ""
                raise RuntimeError(f"Kestrel exited prematurely ({kestrel_proc.returncode}):\n{out}")
            try:
                with opener.open(f"{web_url}/login/Login.html", timeout=1.5) as resp:
                    if resp.status == 200:
                        ready = True
                        break
            except Exception:
                time.sleep(0.2)
        if not ready:
            raise TimeoutError("Kestrel Web did not become ready within 20s")

        # 1. Python QR validation -> real Kestrel HTTP -> MySQL
        val = validate_driver(driver_id, base_url=web_url, service_key=service_key, timeout=4.0)
        assert val["vehiclePlate"] == plate, f"Unexpected plate: {val}"
        session_id = val["sessionId"]
        evidence_session = val["evidenceSession"]
        print(f"  [OK] QR validate_driver -> plate={plate}, session={session_id[:12]}...", flush=True)

        # 2. StreamHub publishes frame -> Admin Cookie login -> Kestrel proxies status & calibrate -> FastAPI
        sample_bgr = np.full((240, 320, 3), (40, 140, 90), dtype=np.uint8)
        hub.set_identity(driver_id, val["driverName"], session_id)
        assert hub.publish(sample_bgr, driver_id, session_id)
        for _ in range(40):
            if hub.status()["ready"]:
                break
            time.sleep(0.05)
        assert hub.status()["ready"]

        admin_opener = build_opener(HTTPCookieProcessor(CookieJar()))
        login_req = Request(
            f"{web_url}/api/auth/login",
            data=json.dumps({"username": admin_user, "password": admin_pass}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with admin_opener.open(login_req, timeout=4.0) as resp:
            assert resp.status == 200
            assert json.load(resp)["role"] == "Admin"

        with admin_opener.open(f"{web_url}/api/ai-stream/vehicles/{plate}/status", timeout=4.0) as resp:
            st = json.load(resp)
            assert st["ready"] is True and st["sessionId"] == session_id, f"Unexpected stream proxy status: {st}"

        cal_req = Request(f"{web_url}/api/ai-stream/vehicles/{plate}/calibrate", data=b"", method="POST")
        with admin_opener.open(cal_req, timeout=4.0) as resp:
            assert resp.status == 200
            assert json.load(resp)["requested"] is True
        assert cal_event.is_set(), "Remote calibrate did not reach FastAPI StreamServer"
        print("  [OK] Admin cookie login + Kestrel->FastAPI /status & /calibrate verified", flush=True)

        # 3. Python DrivingEventRecorder uploads real multipart JPEG -> Kestrel -> MySQL
        with patch.object(cfg, "BASE_DIR", Path(tmp_dir.name)), \
             patch.dict("os.environ", {"PBL4_SERVICE_TOKEN": service_key, "PBL4_WEB_BASE_URL": web_url}):
            recorder = DrivingEventRecorder()
            for etype in ("phone_use", "drowsy", "distracted"):
                assert recorder.submit(
                    sample_bgr, datetime.now(timezone.utc), driver_id, plate, session_id, evidence_session, event_type=etype
                )
            ev_dir = Path(tmp_dir.name) / "data" / "driving-events"
            for _ in range(80):
                cnt = int(run_mysql(mysql_exe, f"SELECT COUNT(*) FROM ai_driving_events WHERE driver_id = '{driver_id}'").strip() or "0")
                pending = list(ev_dir.glob("*.pending"))
                if cnt == 3 and not pending:
                    break
                time.sleep(0.1)
            assert cnt == 3, f"Expected 3 persisted events in MySQL, got {cnt}"
            assert not list(ev_dir.glob("*.rejected")), "Unexpected .rejected event files"
            print("  [OK] Python DrivingEventRecorder uploaded phone_use/drowsy/distracted -> Kestrel -> MySQL", flush=True)

        # 4. Admin lists events + reviews distracted=5 pts, drowsy=1 pt, phone_use=3 pts -> Payroll deduction = 900,000 VND
        with admin_opener.open(f"{web_url}/api/ai-driving-events?driverId={driver_id}&type=violations", timeout=4.0) as resp:
            ev_list = json.load(resp)["events"]
        assert len(ev_list) == 3
        by_type = {ev["eventType"]: ev["id"] for ev in ev_list}
        for etype, pts in (("phone_use", 3), ("drowsy", 1), ("distracted", 5)):
            rev_req = Request(
                f"{web_url}/api/ai-driving-events/{by_type[etype]}/review",
                data=json.dumps({"status": "approved", "points": pts}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with admin_opener.open(rev_req, timeout=4.0) as resp:
                assert resp.status == 200
                assert json.load(resp)["pointsDeducted"] == pts

        with admin_opener.open(
            f"{web_url}/api/payroll?month={local_now.month}&year={local_now.year}&search={driver_id}", timeout=4.0
        ) as resp:
            payroll_rows = json.load(resp)
        assert len(payroll_rows) == 1
        assert float(payroll_rows[0]["deduction"]) == 900_000.0
        assert float(payroll_rows[0]["netSalary"]) == 9_600_000.0
        print("  [OK] Admin review (distracted 5đ + drowsy 1đ + phone 3đ = 900.000đ) -> Payroll verified", flush=True)

        # 5. Driver logs in via HTTP & downloads own evidence JPEG
        drv_opener = build_opener(HTTPCookieProcessor(CookieJar()))
        drv_login = Request(
            f"{web_url}/api/auth/login",
            data=json.dumps({"username": driver_user, "password": driver_pass}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with drv_opener.open(drv_login, timeout=4.0) as resp:
            assert resp.status == 200 and json.load(resp)["role"] == "Driver"

        with drv_opener.open(f"{web_url}/api/ai-driving-events/{by_type['distracted']}/image", timeout=4.0) as resp:
            jpg_bytes = resp.read()
            assert resp.status == 200
            assert jpg_bytes.startswith(b"\xff\xd8") and jpg_bytes.endswith(b"\xff\xd9")
        print("  [OK] Driver HTTP cookie login & evidence JPEG download verified", flush=True)

        # 6. ESP32 alert delivery across all 4 types
        alerts_sender = Esp32AlertSender("127.0.0.1", audio_key, port=esp_srv.server_address[1])
        now = time.monotonic()
        for kind in ("drowsy", "yawn", "inattentive_gaze", "phone"):
            assert alerts_sender.submit(kind, now)
        assert esp_done.wait(timeout=4.0), f"Timed out waiting for ESP32 alerts; got {esp_alerts}"
        print("  [OK] ESP32AlertSender delivered all 4 alert tracks over HTTP", flush=True)

    finally:
        if alerts_sender is not None:
            alerts_sender.close()
        if recorder is not None:
            recorder.close()
        if kestrel_proc is not None:
            kestrel_proc.terminate()
            try:
                kestrel_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                kestrel_proc.kill()
        stream_srv.close()
        hub.close()
        esp_srv.shutdown()
        esp_srv.server_close()
        tmp_dir.cleanup()
        run_mysql(mysql_exe, cleanup_sql)


def main() -> int:
    run_step(
        "STAGE 1: Python AI, Firmware Contract, StreamHub, Recorder & best2.pt Suite",
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
        AI_ROOT,
    )
    run_step(
        "STAGE 2: ASP.NET Core Web & MySQL xUnit Suite",
        ["dotnet", "test", str(WEB_TEST_CSPROJ), "--no-restore", "--verbosity", "normal"],
        WEB_ROOT,
    )
    run_live_cross_process_stage()
    print("\nALL SYSTEM TEST STAGES PASSED CLEANLY.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
