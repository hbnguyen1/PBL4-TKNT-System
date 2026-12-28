# Firmware ESP32-CAM (Cabin Hardware)

Firmware dành cho board **AI-Thinker ESP32-CAM** kết hợp **2 LED cảnh báo** và **DFPlayer Mini + loa 3W**.

## Các bản sketch

- `PBL4_ESP32CAM_19FPS_ALERTS/PBL4_ESP32CAM_19FPS_ALERTS.ino`: bản chuẩn (`FRAMESIZE_QVGA` 320x240, `jpeg_quality = 15`), phát MJPEG stream tại `:81/stream` và nhận lệnh cảnh báo tại `:80/alert` (cùng `/status`, `/capture`).
- `PBL4_ESP32CAM_19FPS_ALERTS_Q19/PBL4_ESP32CAM_19FPS_ALERTS_Q19.ino`: bản tinh chỉnh `jpeg_quality = 19` giúp giảm kích thước frame JPEG cho môi trường Wi-Fi `2.4 GHz` nhiều nhiễu.
- `hardware_tests/`:
  - `PBL4_DFPLAYER_TEST/`: kiểm tra phát âm thanh UART qua DFPlayer Mini độc lập.
  - `PBL4_LED_CAM_TEST/`: kiểm tra LED cảnh báo và MJPEG camera ở chế độ AP thử nghiệm.

## Sơ đồ chân (AI-Thinker ESP32-CAM)

| Thành phần | Chân ESP32-CAM | Ghi chú |
| --- | --- | --- |
| LED đỏ (nhấp nháy) | `GPIO12` | Mắc `GPIO12 -> điện trở -> LED -> GND`; **không kéo mức HIGH khi boot** |
| LED trắng | `GPIO13` | `GPIO13 -> điện trở -> LED -> GND` |
| DFPlayer Mini RX | `GPIO14` (`UART1 TX`) | Cần chung `GND`; không dùng khe thẻ microSD trên ESP32-CAM khi chạy cùng chân này |
| LED trạng thái tích hợp | `GPIO33` (active LOW) | Báo trạng thái kết nối Wi-Fi khi khởi động |

## Cấu hình trước khi nạp qua Arduino IDE

Mở file `.ino` muốn dùng và thay 3 giá trị giữ chỗ ở đầu file:

```cpp
const char* WIFI_SSID     = "YOUR_WIFI_SSID";
const char* WIFI_PASSWORD = "YOUR_WIFI_PASSWORD";
static const char* AUDIO_API_TOKEN = "CHANGE_ME_AUDIO_KEY";
```

- `WIFI_SSID` phải là mạng **2.4 GHz** (ESP32-CAM không hỗ trợ 5 GHz).
- `AUDIO_API_TOKEN` phải khớp với biến môi trường `PBL4_AUDIO_KEY` khi chạy chương trình Python AI.
- Sau khi nạp xong, mở **Serial Monitor (`115200 baud`)** để lấy IP của ESP32-CAM truyền cho `--esp32-ip` hoặc cập nhật trong `ai-monitoring/pbl4/config.py`.
