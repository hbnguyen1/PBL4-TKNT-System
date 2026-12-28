// Standalone LED and MJPEG test for the AI Thinker ESP32-CAM.
// Leave the ESP32-CAM's onboard microSD slot empty for this test.
// LED wiring: GPIO -> series resistor -> LED anode, LED cathode -> GND.
// GPIO12 is a boot strapping pin; do not pull it up while the board resets.

#include "esp_camera.h"
#include "esp_http_server.h"
#include <WiFi.h>

constexpr uint8_t WHITE_LED = 13;
constexpr uint8_t RED_LED = 12;
constexpr uint8_t CAMERA_FLASH_LED = 4;
constexpr uint32_t RED_HALF_PERIOD_MS = 300;

constexpr char TEST_SSID[] = "PBL4-LED-CAM";
constexpr char TEST_PASSWORD[] = "ledcam-test";
const IPAddress TEST_IP(192, 168, 4, 1);
const IPAddress TEST_NETMASK(255, 255, 255, 0);

struct LedStep {
    uint32_t durationMs;
    bool whiteOn;
    bool redOn;
    bool redBlink;
    const char* label;
};

constexpr LedStep LED_STEPS[] = {
    {3000, true,  false, false, "White ON, red OFF"},
    {1000, false, false, false, "Both OFF"},
    {3000, false, true,  false, "White OFF, red ON"},
    {4000, false, true,  true,  "White OFF, red blinking"},
};

static void updateLedTest() {
    static size_t stepIndex = 0;
    static uint32_t stepStartedAt = 0;
    static bool started = false;
    const uint32_t now = millis();

    if (!started || now - stepStartedAt >= LED_STEPS[stepIndex].durationMs) {
        if (started) {
            stepIndex = (stepIndex + 1) % (sizeof(LED_STEPS) / sizeof(LED_STEPS[0]));
        }
        stepStartedAt = now;
        started = true;
        Serial.printf("[LED] %s\n", LED_STEPS[stepIndex].label);
    }

    const LedStep& step = LED_STEPS[stepIndex];
    const bool blinkOn = ((now - stepStartedAt) / RED_HALF_PERIOD_MS) % 2 == 0;
    const bool redOn = step.redOn && (!step.redBlink || blinkOn);
    digitalWrite(WHITE_LED, step.whiteOn ? HIGH : LOW);
    digitalWrite(RED_LED, redOn ? HIGH : LOW);
}

static bool initCamera() {
    // AI Thinker ESP32-CAM pinout and the project's QVGA JPEG settings.
    camera_config_t camera = {};
    camera.ledc_channel = LEDC_CHANNEL_0;
    camera.ledc_timer = LEDC_TIMER_0;
    camera.pin_d0 = 5;
    camera.pin_d1 = 18;
    camera.pin_d2 = 19;
    camera.pin_d3 = 21;
    camera.pin_d4 = 36;
    camera.pin_d5 = 39;
    camera.pin_d6 = 34;
    camera.pin_d7 = 35;
    camera.pin_xclk = 0;
    camera.pin_pclk = 22;
    camera.pin_vsync = 25;
    camera.pin_href = 23;
    camera.pin_sccb_sda = 26;
    camera.pin_sccb_scl = 27;
    camera.pin_pwdn = 32;
    camera.pin_reset = -1;
    camera.xclk_freq_hz = 20000000;
    camera.pixel_format = PIXFORMAT_JPEG;
    camera.frame_size = FRAMESIZE_QVGA;
    camera.jpeg_quality = 12;

    const bool hasPsram = psramFound();
    camera.fb_count = hasPsram ? 2 : 1;
    camera.grab_mode = hasPsram ? CAMERA_GRAB_LATEST : CAMERA_GRAB_WHEN_EMPTY;
    camera.fb_location = hasPsram ? CAMERA_FB_IN_PSRAM : CAMERA_FB_IN_DRAM;

    const esp_err_t status = esp_camera_init(&camera);
    if (status != ESP_OK) {
        Serial.printf("[CAM] Init failed: %s (0x%x)\n", esp_err_to_name(status),
                      static_cast<unsigned>(status));
        return false;
    }

    Serial.printf("[CAM] QVGA 320x240, %s\n", hasPsram ? "2 PSRAM buffers" : "1 DRAM buffer");
    return true;
}

static esp_err_t streamHandler(httpd_req_t* request) {
    constexpr char contentType[] = "multipart/x-mixed-replace;boundary=pbl4_frame";
    constexpr char partHeader[] = "\r\n--pbl4_frame\r\nContent-Type: image/jpeg\r\n"
                                  "Content-Length: %u\r\n\r\n";

    esp_err_t sent = httpd_resp_set_type(request, contentType);
    if (sent != ESP_OK) {
        return sent;
    }

    char header[112];
    while (true) {
        const uint32_t frameStarted = micros();
        camera_fb_t* frame = esp_camera_fb_get();
        if (frame == nullptr) {
            Serial.println("[CAM] Capture failed");
            return ESP_FAIL;
        }

        const int length = snprintf(header, sizeof(header), partHeader, static_cast<unsigned>(frame->len));
        if (length <= 0 || length >= static_cast<int>(sizeof(header)) || frame->format != PIXFORMAT_JPEG) {
            esp_camera_fb_return(frame);
            return ESP_FAIL;
        }

        sent = httpd_resp_send_chunk(request, header, length);
        if (sent == ESP_OK) {
            sent = httpd_resp_send_chunk(request, reinterpret_cast<const char*>(frame->buf), frame->len);
        }
        esp_camera_fb_return(frame);
        if (sent != ESP_OK) {
            return sent;
        }
        if (micros() - frameStarted < portTICK_PERIOD_MS * 1000U) {
            vTaskDelay(1);
        }
    }
}

static esp_err_t indexHandler(httpd_req_t* request) {
    constexpr char page[] =
        "<!doctype html><html lang='vi'><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        "<title>PBL4 LED + CAM</title><h1>PBL4 LED + CAM</h1>"
        "<img alt='Camera ESP32-CAM' style='width:100%;max-width:640px' "
        "src='http://192.168.4.1:81/stream'></html>";
    httpd_resp_set_type(request, "text/html; charset=utf-8");
    return httpd_resp_send(request, page, HTTPD_RESP_USE_STRLEN);
}

static bool startHttpServer(uint16_t port, uint16_t controlPort, const char* uri,
                            esp_err_t (*handler)(httpd_req_t*)) {
    httpd_config_t config = HTTPD_DEFAULT_CONFIG();
    config.server_port = port;
    config.ctrl_port = controlPort;
    config.send_wait_timeout = 3;
    config.stack_size = 8192;

    httpd_handle_t server = nullptr;
    esp_err_t status = httpd_start(&server, &config);
    if (status == ESP_OK) {
        httpd_uri_t route = {};
        route.uri = uri;
        route.method = HTTP_GET;
        route.handler = handler;
        status = httpd_register_uri_handler(server, &route);
        if (status != ESP_OK) {
            httpd_stop(server);
        }
    }

    if (status != ESP_OK) {
        Serial.printf("[HTTP] Could not start port %u: %s\n", port, esp_err_to_name(status));
        return false;
    }
    return true;
}

void setup() {
    Serial.begin(115200);
    pinMode(WHITE_LED, OUTPUT);
    pinMode(RED_LED, OUTPUT);
    pinMode(CAMERA_FLASH_LED, OUTPUT);
    digitalWrite(WHITE_LED, HIGH);
    digitalWrite(RED_LED, LOW);
    digitalWrite(CAMERA_FLASH_LED, LOW);

    Serial.println("\n[PBL4] LED and camera test");
    if (!initCamera()) {
        Serial.println("[CAM] LED test continues without video");
        return;
    }

    if (!WiFi.mode(WIFI_AP) || !WiFi.softAPConfig(TEST_IP, TEST_IP, TEST_NETMASK) ||
        !WiFi.softAP(TEST_SSID, TEST_PASSWORD)) {
        Serial.println("[WiFi] Could not start access point. LED test continues.");
        return;
    }
    Serial.printf("[WiFi] Join %s\n", TEST_SSID);

    if (startHttpServer(81, 32769, "/stream", streamHandler)) {
        Serial.println("[CAM] http://192.168.4.1:81/stream");
        if (startHttpServer(80, 32768, "/", indexHandler)) {
            Serial.println("[CAM] http://192.168.4.1/");
        }
    }
}

void loop() {
    updateLedTest();
    delay(10);
}
