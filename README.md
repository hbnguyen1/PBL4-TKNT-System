# PBL4 — Hệ thống Giám sát Trạng thái Tài xế & Quản lý Xe (TKNT System)

Hệ thống giám sát hành vi tài xế theo thời gian thực gồm 3 khối phối hợp:
1. **Khối cabin (`firmware/`):** ESP32-CAM AI-Thinker thu luồng video MJPEG (`:81/stream`) và điều khiển cảnh báo tại chỗ qua 2 LED + DFPlayer Mini + loa 3W (`:80/alert`).
2. **Khối xử lý AI (`ai-monitoring/`):** Python dùng MediaPipe FaceMesh + `solvePnP` và mô hình đa nhiệm `YOLO11n` (`models/best2.pt`) phát hiện buồn ngủ (`DROWSY`), ngáp (`YAWN`), mất tập trung (`DISTRACTED` + chống lách góc nghiêng), dùng điện thoại (`PHONE USE`) và quét mã QR nhận diện tài xế (`TX-xxx`).
3. **Khối quản lý Web (`Driver_Manager_Web/` & `Driver_Manager_Web.Tests/`):** ASP.NET Core (.NET 10) + MySQL lưu hồ sơ tài xế, xe, phiên giám sát, xem video trực tiếp qua bridge `:8001`, duyệt/từ chối sự kiện vi phạm kèm ảnh bằng chứng và tính điểm trừ lương.

---

## Cấu trúc thư mục

```text
PBL4-TKNT-System/
├── Driver_Manager_Web/          # Web ASP.NET Core & API nội bộ (cổng 5005)
│   ├── Controllers/             # Auth, Drivers, Vehicles, Finance, AI bridge/events
│   ├── Data/                    # Script SQL khởi tạo & cập nhật bảng
│   ├── Models/                  # Kết nối MySQL & các thực thể dữ liệu
│   ├── Properties/              # launchSettings.json (chứa placeholder AiStream__ServiceKey)
│   ├── assets/ & views/         # Giao diện Admin / Driver (HTML/CSS/JS)
│   └── Driver_Manager_Web.slnx  # File solution cho Visual Studio
├── Driver_Manager_Web.Tests/    # Kiểm thử tích hợp xUnit cho Web & MySQL
├── ai-monitoring/               # Pipeline AI Python (V3 modular)
│   ├── main.py                  # Điểm chạy chính (--camera ESP32|LAPTOP|AUTO, --web-stream)
│   ├── pbl4/                    # Modules: camera, pipeline, inference, qr, streaming, alerts...
│   ├── models/                  # best2.pt (chính) và best.pt (dự phòng/đối chiếu test)
│   ├── tools/                   # Check model, benchmark, run_system_tests.py
│   └── tests/                   # Bộ unittest Python (tất cả mock phần cứng)
└── firmware/                    # Mã nguồn ESP32-CAM + LED + DFPlayer Mini
    ├── PBL4_ESP32CAM_19FPS_ALERTS/
    ├── PBL4_ESP32CAM_19FPS_ALERTS_Q19/
    └── hardware_tests/
```

---

## Hướng dẫn cài đặt & chạy nhanh

### 1. Cơ sở dữ liệu MySQL
Import script SQL trong `Driver_Manager_Web/Data/`:
1. `Database.sql` (tạo schema `driverwebdb` và dữ liệu mẫu).
2. `AddDistractedAndCustomPoints.sql` (bổ sung hỗ trợ sự kiện mất tập trung và tùy chỉnh điểm trừ).

Chuỗi kết nối mặc định nằm trong `Driver_Manager_Web/appsettings.json` (`Server=127.0.0.1;Port=3306;Database=driverwebdb;User=root;Password=;`).

### 2. Web ASP.NET Core (`Driver_Manager_Web/`)
Mở `Driver_Manager_Web/Driver_Manager_Web.slnx` bằng Visual Studio (hoặc chạy bằng `dotnet run`), đồng thời đặt `AiStream__ServiceKey` khớp với `PBL4_SERVICE_TOKEN` bên Python:

- Sửa `"AiStream__ServiceKey"` trong `Driver_Manager_Web/Properties/launchSettings.json` (thay giá trị mẫu `CHANGE_ME_SERVICE_KEY` trước khi chạy local, **không commit key thật lên Git**), hoặc
- Truyền biến môi trường trước khi chạy bằng CLI:

```powershell
cd Driver_Manager_Web
$env:AiStream__ServiceKey = "<YOUR_SERVICE_KEY>"
dotnet run --launch-profile http
```

Web mặc định chạy tại `http://localhost:5005`.

### 3. Chương trình Python AI (`ai-monitoring/`)
Khuyến nghị dùng Python 3.11:

```powershell
cd ai-monitoring
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python main.py --check
```

Chạy giám sát kết nối Web (`--web-stream`) và ESP32-CAM:

```powershell
$env:PBL4_SERVICE_TOKEN = "<YOUR_SERVICE_KEY>"   # Khớp với AiStream__ServiceKey của Web
$env:PBL4_AUDIO_KEY = "<YOUR_AUDIO_KEY>"         # Khớp với AUDIO_API_TOKEN trong firmware .ino
python main.py --camera ESP32 --web-stream --esp32-ip <ESP32_IP>
```

Nếu chưa có ESP32-CAM, dùng webcam laptop để thử nhanh luồng AI + Web:

```powershell
python main.py --camera LAPTOP --web-stream
```

### 4. Firmware ESP32-CAM (`firmware/`)
Xem chi tiết nối chân và cấu hình trong [`firmware/README.md`](firmware/README.md). Trước khi nạp bằng Arduino IDE, cập nhật `WIFI_SSID` (`2.4 GHz`), `WIFI_PASSWORD` và `AUDIO_API_TOKEN`.

---

## Kiểm thử tự động

```powershell
# 1. Unit test Python (không cần camera hay tải model thật)
cd ai-monitoring
python -m unittest discover -s tests -v

# 2. Kiểm tra kiến trúc & suy luận unified checkpoint best2.pt
python -m tools.check_unified_inference

# 3. Kiểm thử Web & Database (.NET xUnit — cần MySQL đang chạy)
cd ..\Driver_Manager_Web.Tests
dotnet test
```
