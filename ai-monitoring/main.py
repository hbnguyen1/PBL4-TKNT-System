"""PBL4 entry point. Run python main.py --help for camera/configuration options."""
import argparse
import sys

from pbl4 import config


def main(argv=None):
    parser = argparse.ArgumentParser(description="PBL4 driver monitoring — modular V3")
    parser.add_argument("--camera", choices=("ESP32", "LAPTOP", "AUTO"))
    parser.add_argument("--esp32-ip", help="ESP32-CAM IP address")
    parser.add_argument("--phone-mirror", action="store_true", help="Try a mirrored image when a sampled frame has no phone detection")
    parser.add_argument("--phone-debug", action="store_true", help="Show phone detection and confirmation status in the console")
    parser.add_argument("--no-phone", action="store_true", help="Disable phone detection")
    parser.add_argument("--check", action="store_true", help="Check dependencies and paths without opening a camera")
    parser.add_argument("--web-stream", action="store_true", help="Serve QR-gated AI video for ASP.NET on 127.0.0.1:8001")
    args = parser.parse_args(argv)
    config.PHONE_DEBUG = args.phone_debug
    config.PHONE_MIRROR_FALLBACK = args.phone_mirror
    if args.camera:
        config.CAMERA_MODE = args.camera
    if args.esp32_ip:
        config.ESP32_IP = args.esp32_ip
        config.STREAM_URL = f"http://{args.esp32_ip}:81/stream"
    if args.no_phone:
        config.PHONE_DETECTION_ENABLED = False
    if args.web_stream:
        config.WEB_STREAM_ENABLED = True

    if args.check:
        from pbl4.diagnostics import check_environment

        return check_environment()
    try:
        from pbl4.application import run

        return run()
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"Cannot start/continue PBL4: {exc}", file=sys.stderr)
        print("Run python main.py --check to inspect dependencies and model paths.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
