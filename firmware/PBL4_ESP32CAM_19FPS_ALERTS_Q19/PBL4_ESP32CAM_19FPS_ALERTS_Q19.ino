// PBL4 AI Thinker ESP32-CAM firmware.
// Camera and MJPEG handlers originate from sketch_nov3a.ino.
// The existing Wi-Fi and alert credentials are local configuration.

#include "esp_camera.h"
#include "esp_system.h"
#include <WiFi.h>
#include "esp_http_server.h"
#include <HardwareSerial.h>
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "lwip/sockets.h"
#include "lwip/tcp.h"

// =====================================================
// 1. WIFI CONFIGURATION
// =====================================================
const char* WIFI_SSID     = "YOUR_WIFI_SSID";
const char* WIFI_PASSWORD = "YOUR_WIFI_PASSWORD";

// =====================================================
// 2. AI-THINKER ESP32-CAM PIN CONFIGURATION
// =====================================================
#define PWDN_GPIO_NUM     32
#define RESET_GPIO_NUM    -1
#define XCLK_GPIO_NUM      0
#define SIOD_GPIO_NUM     26
#define SIOC_GPIO_NUM     27

#define Y9_GPIO_NUM       35
#define Y8_GPIO_NUM       34
#define Y7_GPIO_NUM       39
#define Y6_GPIO_NUM       36
#define Y5_GPIO_NUM       21
#define Y4_GPIO_NUM       19
#define Y3_GPIO_NUM       18
#define Y2_GPIO_NUM        5

#define VSYNC_GPIO_NUM    25
#define HREF_GPIO_NUM     23
#define PCLK_GPIO_NUM     22

#define LED_GPIO_NUM       4
#define STATUS_LED_GPIO    33  // Built-in red status LED on AI-Thinker ESP32-CAM (active LOW)

// =====================================================
// 2A. DRIVER ALERT HARDWARE - external components
// GPIO12: red LED, GPIO13: white LED, GPIO14: UART TX -> DFPlayer RX
// IMPORTANT: GPIO12 is an ESP32 boot strapping pin. Wire the LED
// as GPIO12 -> resistor -> LED -> GND; NEVER pull GPIO12 high at boot.
// External ESP32-CAM microSD socket must NOT be in use with these pins.
// =====================================================
#define ALERT_RED_GPIO       12
#define ALERT_WHITE_GPIO     13
#define DFPLAYER_TX_GPIO     14

// Set to false if the physical LEDs are wired active LOW.
static const bool ALERT_LEDS_ACTIVE_HIGH = true;

// Change this private key. Python must send the same value in the
// X-PBL4-Audio-Key header. Keep the real key OUT of GitHub.
static const char* AUDIO_API_TOKEN = "CHANGE_ME_AUDIO_KEY";

// false: select tracks by the DFPlayer's SD index, for files at the card root.
// true: select /mp3/000N.mp3 by its four-digit number.
static constexpr bool AUDIO_USE_MP3_FOLDER = true;
static constexpr uint8_t DFPLAYER_PLAY = AUDIO_USE_MP3_FOLDER ? 0x12 : 0x03;
// Lowered from 28 to 18 to reduce speaker current spikes on USB/breadboard power.
// Raise back up to 24-28 when DFPlayer uses a dedicated 5V supply.
static constexpr uint8_t DFPLAYER_VOLUME = 18;
static constexpr uint32_t DFPLAYER_STARTUP_MS = 4000;
static const uint32_t ALERT_HOLD_MS = 10000;     // auto return to idle
static const uint32_t AUDIO_COOLDOWN_MS = 20000; // per violation type
static const uint32_t RED_BLINK_INTERVAL_MS = 300;

// Internal alert IDs. Audio track selection is defined below.
enum AlertCode : uint8_t {
    ALERT_NORMAL = 0,
    ALERT_DROWSY = 1,
    ALERT_PHONE = 2,
    ALERT_DISTRACTED = 3,
    ALERT_YAWN = 4,
    ALERT_TAKE_A_BREAK = 5
};

// SD index follows the card's file order. Audition 1-5 and adjust this table
// if the phrases were copied in a different order. 0 means LED-only.
// Order: normal, drowsy, phone, distraction, yawn, take_a_break.
static constexpr uint8_t SD_INDEX_BY_ALERT[ALERT_TAKE_A_BREAK + 1] = {0, 1, 2, 4, 0, 5};
static constexpr uint8_t MP3_TRACK_BY_ALERT[ALERT_TAKE_A_BREAK + 1] = {0, 1, 2, 3, 0, 4};

struct AlertCommand { uint8_t code; };
struct AlertState {
    uint8_t code;
    uint32_t expiresMs;
};

static QueueHandle_t alertQueue = nullptr;
static HardwareSerial dfplayerSerial(1); // UART1, TX-only; Serial stays on USB
static uint32_t dfplayerStartedAt = 0;
static AlertState activeAlert = {ALERT_NORMAL, 0};
static portMUX_TYPE alertStateMux = portMUX_INITIALIZER_UNLOCKED;
static uint32_t lastAudioAt[ALERT_TAKE_A_BREAK + 1] = {0};
static bool hasPlayed[ALERT_TAKE_A_BREAK + 1] = {false};
// Output timers belong to loop() and run independently of the last HTTP alert.
static bool ledWarningActive = false;
static bool audioWarningActive = false;
static uint32_t ledExpiresMs = 0;
static uint32_t audioExpiresMs = 0;

static AlertState readAlertState() {
    portENTER_CRITICAL(&alertStateMux);
    const AlertState snapshot = activeAlert;
    portEXIT_CRITICAL(&alertStateMux);
    return snapshot;
}

static void setAlertState(uint8_t code, uint32_t expiresMs) {
    portENTER_CRITICAL(&alertStateMux);
    activeAlert = {code, expiresMs};
    portEXIT_CRITICAL(&alertStateMux);
}

static uint8_t audioTrackFor(uint8_t code) {
    return AUDIO_USE_MP3_FOLDER ? MP3_TRACK_BY_ALERT[code] : SD_INDEX_BY_ALERT[code];
}

static bool alertUsesLed(uint8_t code) {
    return code == ALERT_DROWSY || code == ALERT_PHONE ||
           code == ALERT_YAWN || code == ALERT_TAKE_A_BREAK;
}

static const char* alertName(uint8_t code) {
    switch (code) {
        case ALERT_NORMAL: return "normal";
        case ALERT_DROWSY: return "drowsy";
        case ALERT_PHONE: return "phone";
        case ALERT_DISTRACTED: return "inattentive_gaze";
        case ALERT_YAWN: return "yawn";
        case ALERT_TAKE_A_BREAK: return "take_a_break";
        default: return "unknown";
    }
}

static int alertFromName(const char* name) {
    if (strcmp(name, "normal") == 0 || strcmp(name, "clear") == 0)
        return ALERT_NORMAL;
    if (strcmp(name, "drowsy") == 0 || strcmp(name, "closed_eyes") == 0)
        return ALERT_DROWSY;
    if (strcmp(name, "phone") == 0) return ALERT_PHONE;
    if (strcmp(name, "inattentive_gaze") == 0 || strcmp(name, "distracted") == 0)
        return ALERT_DISTRACTED;
    if (strcmp(name, "yawn") == 0) return ALERT_YAWN;
    if (strcmp(name, "take_a_break") == 0) return ALERT_TAKE_A_BREAK;
    return -1;
}

static void writeLed(uint8_t gpio, bool on) {
    digitalWrite(gpio, (on == ALERT_LEDS_ACTIVE_HIGH) ? HIGH : LOW);
}

static void blinkCamLed(uint8_t count, uint16_t onMs, uint16_t offMs) {
    for (uint8_t i = 0; i < count; ++i) {
        digitalWrite(STATUS_LED_GPIO, LOW);   // active LOW -> ON
        delay(onMs);
        digitalWrite(STATUS_LED_GPIO, HIGH);  // active LOW -> OFF
        if (i + 1 < count) delay(offMs);
    }
}

// Native DFPlayer command format, so no extra Arduino library is needed.
// DFPlayer protocol: 7E FF 06 CMD 00 PH PL CHECK_H CHECK_L EF
static void dfSendCommand(uint8_t cmd, uint16_t argument) {
    const uint8_t hi = (argument >> 8) & 0xFF;
    const uint8_t lo = argument & 0xFF;
    const uint16_t sum = 0xFF + 0x06 + cmd + hi + lo;
    const uint16_t checksum = (uint16_t)(0 - sum);
    const uint8_t packet[10] = {
        0x7E, 0xFF, 0x06, cmd, 0x00,
        hi, lo,
        (uint8_t)(checksum >> 8), (uint8_t)checksum, 0xEF
    };
    dfplayerSerial.write(packet, sizeof(packet));
}

static void initAlertHardware() {
    // Set LOW before switching the boot strapping pin to output mode.
    digitalWrite(ALERT_RED_GPIO, LOW);
    digitalWrite(ALERT_WHITE_GPIO, LOW);
    pinMode(ALERT_RED_GPIO, OUTPUT);
    pinMode(ALERT_WHITE_GPIO, OUTPUT);
    writeLed(ALERT_RED_GPIO, false);
    writeLed(ALERT_WHITE_GPIO, true);

    // The DFPlayer RX is connected to ESP32 GPIO14.
    // Only TX is used; we cannot verify DFPlayer/SD health without its TX.
    dfplayerSerial.begin(9600, SERIAL_8N1, -1, DFPLAYER_TX_GPIO);
    dfplayerStartedAt = millis();
}

static void configureAudio() {
    // Only during setup, after both camera servers are running.
    const uint32_t elapsed = millis() - dfplayerStartedAt;
    if (elapsed < DFPLAYER_STARTUP_MS) {
        delay(DFPLAYER_STARTUP_MS - elapsed);
    }
    dfSendCommand(0x09, 2); // Select the microSD card in the DFPlayer.
    delay(250);
    dfSendCommand(0x06, DFPLAYER_VOLUME);
    Serial.printf("[AUDIO] UART1 TX ready on IO14, playback mode: %s (no feedback wire)\n",
                  AUDIO_USE_MP3_FOLDER ? "mp3_folder" : "sd_index");
}

// Called ONLY in loop(), never inside HTTP/video handler.
static void applyAlertCommand(uint8_t code) {
    if (code > ALERT_TAKE_A_BREAK) return;
    const uint32_t now = millis();
    const AlertState previous = readAlertState();
    if (code == ALERT_NORMAL) {
        if (audioWarningActive) dfSendCommand(0x16, 0);
        audioWarningActive = false;
        ledWarningActive = false;
        setAlertState(ALERT_NORMAL, 0);
        Serial.println("[ALERT] normal");
        return;
    }

    if (code != ALERT_YAWN || !audioWarningActive) {
        setAlertState(code, now + ALERT_HOLD_MS);
    }
    if (alertUsesLed(code)) {
        ledWarningActive = true;
        ledExpiresMs = now + ALERT_HOLD_MS;
    }
    const uint8_t track = audioTrackFor(code);

    // An LED-only alert never starts or stops playback.
    if (track && (!hasPlayed[code] || now - lastAudioAt[code] >= AUDIO_COOLDOWN_MS)) {
        dfSendCommand(DFPLAYER_PLAY, track);
        audioWarningActive = true;
        audioExpiresMs = now + ALERT_HOLD_MS;
        lastAudioAt[code] = now;
        hasPlayed[code] = true;
        if (AUDIO_USE_MP3_FOLDER) {
            Serial.printf("[AUDIO] requested /mp3/%04u.mp3\n", static_cast<unsigned>(track));
        } else {
            Serial.printf("[AUDIO] requested SD index %u\n", static_cast<unsigned>(track));
        }
    }
    if (previous.code != code) Serial.printf("[ALERT] %s\n", alertName(code));
}

static void updateAlerts() {
    AlertCommand message;
    // Bound work per loop iteration; never block the MJPEG server task.
    for (int i = 0; i < 4 && alertQueue && xQueueReceive(alertQueue, &message, 0) == pdTRUE; ++i) {
        applyAlertCommand(message.code);
    }
    const uint32_t now = millis();
    const AlertState state = readAlertState();
    const bool expired = state.code != ALERT_NORMAL &&
                         static_cast<int32_t>(now - state.expiresMs) >= 0;
    if (audioWarningActive && static_cast<int32_t>(now - audioExpiresMs) >= 0) {
        dfSendCommand(0x16, 0);
        audioWarningActive = false;
    }
    if (ledWarningActive && static_cast<int32_t>(now - ledExpiresMs) >= 0) {
        ledWarningActive = false;
    }
    if (expired) {
        setAlertState(ALERT_NORMAL, 0);
        Serial.println("[ALERT] auto clear after timeout");
    }

    if (!ledWarningActive) {
        writeLed(ALERT_RED_GPIO, false);
        writeLed(ALERT_WHITE_GPIO, true);
    } else {
        writeLed(ALERT_WHITE_GPIO, false);
        writeLed(ALERT_RED_GPIO, ((now / RED_BLINK_INTERVAL_MS) & 1U) == 0);
    }
}

// POST http://ESP_IP/alert?type=phone
// Header: X-PBL4-Audio-Key: <AUDIO_API_TOKEN>
static esp_err_t alert_handler(httpd_req_t* req) {
    char providedKey[96] = {0};
    if (httpd_req_get_hdr_value_str(req, "X-PBL4-Audio-Key", providedKey,
                                     sizeof(providedKey)) != ESP_OK ||
        strlen(AUDIO_API_TOKEN) == 0 ||
        strcmp(providedKey, AUDIO_API_TOKEN) != 0) {
        httpd_resp_send_err(req, HTTPD_401_UNAUTHORIZED, "Invalid audio key");
        return ESP_OK;
    }

    char query[96] = {0};
    char eventName[32] = {0};
    if (httpd_req_get_url_query_str(req, query, sizeof(query)) != ESP_OK ||
        httpd_query_key_value(query, "type", eventName, sizeof(eventName)) != ESP_OK) {
        httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "Use ?type=phone");
        return ESP_OK;
    }
    const int code = alertFromName(eventName);
    if (code < 0) {
        httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "Unknown alert type");
        return ESP_OK;
    }
    AlertCommand message = {(uint8_t)code};
    if (!alertQueue || xQueueSend(alertQueue, &message, 0) != pdTRUE) {
        httpd_resp_set_status(req, "503 Service Unavailable");
        httpd_resp_set_type(req, "text/plain");
        httpd_resp_send(req, "Alert queue full", HTTPD_RESP_USE_STRLEN);
        return ESP_OK;
    }
    httpd_resp_set_type(req, "application/json");
    httpd_resp_set_status(req, "202 Accepted");
    httpd_resp_send(req, "{\"accepted\":true}", HTTPD_RESP_USE_STRLEN);
    return ESP_OK;
}

static const char* resetReasonText(esp_reset_reason_t reason) {
    switch (reason) {
        case ESP_RST_POWERON: return "poweron";
        case ESP_RST_SW: return "sw";
        case ESP_RST_PANIC: return "panic";
        case ESP_RST_INT_WDT: return "int_wdt";
        case ESP_RST_TASK_WDT: return "task_wdt";
        case ESP_RST_WDT: return "wdt";
        case ESP_RST_BROWNOUT: return "brownout";
        default: return "other";
    }
}

static esp_err_t status_handler(httpd_req_t* req) {
    const AlertState state = readAlertState();
    const uint32_t now = millis();
    const uint32_t remaining = state.code != ALERT_NORMAL &&
                               static_cast<int32_t>(state.expiresMs - now) > 0
                                   ? state.expiresMs - now : 0;
    char response[512];
    snprintf(response, sizeof(response),
             "{\"device\":\"ESP32-CAM\",\"alert\":\"%s\",\"track\":%u,"
             "\"remaining_ms\":%lu,\"rssi_dbm\":%ld,\"reset_reason\":\"%s\","
             "\"audio_feedback\":false,\"audio_mode\":\"%s\","
             "\"alert_outputs\":{\"phone\":\"led_audio\",\"drowsy\":\"led_audio\","
             "\"inattentive_gaze\":\"audio\",\"yawn\":\"led\",\"take_a_break\":\"led_audio\"}}",
             alertName(state.code), static_cast<unsigned>(audioTrackFor(state.code)),
             static_cast<unsigned long>(remaining), static_cast<long>(WiFi.RSSI()),
             resetReasonText(esp_reset_reason()),
             AUDIO_USE_MP3_FOLDER ? "mp3_folder" : "sd_index");
    httpd_resp_set_type(req, "application/json");
    return httpd_resp_send(req, response, HTTPD_RESP_USE_STRLEN);
}

// =====================================================
// 3. HTTP SERVER
// =====================================================
httpd_handle_t camera_httpd = NULL;
httpd_handle_t stream_httpd = NULL;

static const char* STREAM_CONTENT_TYPE =
    "multipart/x-mixed-replace;boundary=123456789000000000000987654321";

static const char* STREAM_BOUNDARY =
    "\r\n--123456789000000000000987654321\r\n";

static const char* STREAM_PART =
    "%sContent-Type: image/jpeg\r\n"
    "Content-Length: %zu\r\n\r\n";

// =====================================================
// 4. ROOT PAGE
// =====================================================
static esp_err_t index_handler(httpd_req_t* req) {
    String ip = WiFi.localIP().toString();

    String html =
        "<!DOCTYPE html>"
        "<html>"
        "<head>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        "<title>ESP32-CAM</title>"
        "<style>"
        ".camera-frame{position:relative;width:100%;max-width:480px;aspect-ratio:3/4;"
        "margin:auto;overflow:hidden}"
        ".camera-frame img{position:absolute;top:50%;left:50%;width:133.333333%;height:75%;"
        "object-fit:contain;transform:translate(-50%,-50%) rotate(-90deg)}"
        "</style>"
        "</head>"
        "<body style='text-align:center;font-family:Arial;'>"
        "<h2>ESP32-CAM Stream</h2>"
        "<p>Camera IP: " + ip + "</p>"
        "<div class='camera-frame'><img alt='ESP32-CAM stream' src='http://" + ip +
        ":81/stream'></div>"
        "</body>"
        "</html>";

    httpd_resp_set_type(req, "text/html");
    return httpd_resp_send(req, html.c_str(), html.length());
}

// =====================================================
// 5. SINGLE JPEG CAPTURE
// =====================================================
static esp_err_t capture_handler(httpd_req_t* req) {
    camera_fb_t* fb = esp_camera_fb_get();

    if (!fb) {
        httpd_resp_send_500(req);
        return ESP_FAIL;
    }

    httpd_resp_set_type(req, "image/jpeg");
    httpd_resp_set_hdr(req, "Content-Disposition", "inline; filename=capture.jpg");

    esp_err_t res = httpd_resp_send(
        req,
        (const char*)fb->buf,
        fb->len
    );

    esp_camera_fb_return(fb);
    return res;
}

// =====================================================
// 6. MJPEG STREAM HANDLER
// =====================================================
static constexpr uint32_t STREAM_TARGET_FPS = 19;
static constexpr uint32_t STREAM_FRAME_INTERVAL_US = 1000000UL / STREAM_TARGET_FPS;

static esp_err_t stream_handler(httpd_req_t* req) {
    // Keep small HTTP chunks from waiting for the next TCP write.
    const int fd = httpd_req_to_sockfd(req);
    const int no_delay = 1;
    if (fd < 0 || setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &no_delay, sizeof(no_delay)) != 0) {
        Serial.println("[MJPEG] Could not enable TCP_NODELAY");
    }

    esp_err_t res = httpd_resp_set_type(req, STREAM_CONTENT_TYPE);
    if (res != ESP_OK) {
        return res;
    }
    res = httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
    if (res != ESP_OK) {
        return res;
    }

    struct TxBuffer {
        uint8_t* data = nullptr;
        size_t cap = 0;
        ~TxBuffer() { free(data); }
    } tx_buf;

    char part_buf[128];
    uint32_t window_start_us = micros();
    uint32_t frame_count = 0;
    uint64_t jpeg_bytes = 0;
    uint64_t capture_us = 0;
    uint64_t header_send_us = 0;
    uint64_t jpeg_send_us = 0;
    uint32_t max_send_us = 0;

    while (WiFi.status() == WL_CONNECTED) {
        const uint32_t frame_started_us = micros();
        camera_fb_t* fb = esp_camera_fb_get();
        const uint32_t captured_us = micros();

        if (!fb) {
            Serial.println("Camera capture failed");
            return ESP_FAIL;
        }
        if (fb->format != PIXFORMAT_JPEG) {
            Serial.println("Frame is not JPEG");
            esp_camera_fb_return(fb);
            return ESP_FAIL;
        }

        // Coalesce boundary/headers + JPEG payload into one chunk to halve TCP writes on Wi-Fi.
        const size_t jpeg_size = fb->len;
        const int header_len = snprintf(
            part_buf, sizeof(part_buf), STREAM_PART, STREAM_BOUNDARY, jpeg_size
        );
        if (header_len <= 0 || static_cast<size_t>(header_len) >= sizeof(part_buf)) {
            esp_camera_fb_return(fb);
            return ESP_FAIL;
        }

        const size_t total_len = static_cast<size_t>(header_len) + jpeg_size;
        if (total_len > tx_buf.cap) {
            const size_t next_cap = (total_len + 4095U) & ~static_cast<size_t>(4095U);
            uint8_t* grown = static_cast<uint8_t*>(realloc(tx_buf.data, next_cap));
            if (grown) {
                tx_buf.data = grown;
                tx_buf.cap = next_cap;
            }
        }

        const uint32_t send_started_us = micros();
        uint32_t header_sent_us = send_started_us;
        if (tx_buf.data && total_len <= tx_buf.cap) {
            memcpy(tx_buf.data, part_buf, static_cast<size_t>(header_len));
            memcpy(tx_buf.data + header_len, fb->buf, jpeg_size);
            res = httpd_resp_send_chunk(
                req, reinterpret_cast<const char*>(tx_buf.data), total_len
            );
        } else {
            res = httpd_resp_send_chunk(req, part_buf, header_len);
            header_sent_us = micros();
            if (res == ESP_OK) {
                res = httpd_resp_send_chunk(
                    req, reinterpret_cast<const char*>(fb->buf), jpeg_size
                );
            }
        }
        const uint32_t sent_us = micros();
        esp_camera_fb_return(fb);
        if (res != ESP_OK) {
            // The HTTP server closes the failed socket. Do not send another chunk.
            return res;
        }

        const uint32_t frame_send_us = sent_us - send_started_us;
        frame_count++;
        jpeg_bytes += jpeg_size;
        capture_us += captured_us - frame_started_us;
        header_send_us += header_sent_us - send_started_us;
        jpeg_send_us += sent_us - header_sent_us;
        if (frame_send_us > max_send_us) {
            max_send_us = frame_send_us;
        }
        const uint32_t elapsed_us = sent_us - window_start_us;
        if (elapsed_us >= 5000000U) {
            Serial.printf("[MJPEG] %.1f FPS | JPEG %.1f KiB | capture %.1f ms | "
                          "header %.1f ms | jpeg_send %.1f ms | max_send %.0f ms | RSSI %d dBm\n",
                          frame_count * 1000000.0 / elapsed_us,
                          jpeg_bytes / (1024.0 * frame_count),
                          capture_us / (1000.0 * frame_count),
                          header_send_us / (1000.0 * frame_count),
                          jpeg_send_us / (1000.0 * frame_count),
                          max_send_us / 1000.0,
                          static_cast<int>(WiFi.RSSI()));
            window_start_us = sent_us;
            frame_count = 0;
            jpeg_bytes = capture_us = header_send_us = jpeg_send_us = 0;
            max_send_us = 0;
        }

        // Space out frames only when capture and TCP finish ahead of schedule.
        const uint32_t frame_us = micros() - frame_started_us;
        if (frame_us < STREAM_FRAME_INTERVAL_US) {
            delay((STREAM_FRAME_INTERVAL_US - frame_us + 999U) / 1000U);
        }
    }

    Serial.println("[MJPEG] Wi-Fi disconnected; closing stream");
    return ESP_FAIL;
}

// =====================================================
// 7. START CAMERA HTTP SERVER (PORT 80)
// =====================================================
void startCameraServer() {
    httpd_config_t config = HTTPD_DEFAULT_CONFIG();

    config.server_port = 80;
    config.ctrl_port = 32768;
    config.max_uri_handlers = 8;
    config.lru_purge_enable = true;
    config.recv_wait_timeout = 2;
    config.send_wait_timeout = 2;

    httpd_uri_t index_uri = {
        .uri = "/",
        .method = HTTP_GET,
        .handler = index_handler,
        .user_ctx = NULL
    };

    httpd_uri_t capture_uri = {
        .uri = "/capture",
        .method = HTTP_GET,
        .handler = capture_handler,
        .user_ctx = NULL
    };

    httpd_uri_t alert_uri = {
        .uri = "/alert",
        .method = HTTP_POST,
        .handler = alert_handler,
        .user_ctx = NULL
    };
    httpd_uri_t status_uri = {
        .uri = "/status",
        .method = HTTP_GET,
        .handler = status_handler,
        .user_ctx = NULL
    };

    if (httpd_start(&camera_httpd, &config) == ESP_OK) {
        httpd_register_uri_handler(camera_httpd, &index_uri);
        httpd_register_uri_handler(camera_httpd, &capture_uri);
        httpd_register_uri_handler(camera_httpd, &alert_uri);
        httpd_register_uri_handler(camera_httpd, &status_uri);

        Serial.println("Camera HTTP server started on port 80");
    } else {
        Serial.println("Failed to start camera HTTP server");
    }
}

// =====================================================
// 8. START STREAM SERVER (PORT 81)
// =====================================================
void startStreamServer() {
    httpd_config_t config = HTTPD_DEFAULT_CONFIG();

    config.server_port = 81;
    config.ctrl_port = 32769;
    config.max_uri_handlers = 4;
    config.max_open_sockets = 2;
    config.lru_purge_enable = true;
    config.send_wait_timeout = 2;

    // Increase stack size for stream handling
    config.stack_size = 8192;

    httpd_uri_t stream_uri = {
        .uri = "/stream",
        .method = HTTP_GET,
        .handler = stream_handler,
        .user_ctx = NULL
    };

    if (httpd_start(&stream_httpd, &config) == ESP_OK) {
        httpd_register_uri_handler(stream_httpd, &stream_uri);

        Serial.println("Stream server started on port 81");
    } else {
        Serial.println("Failed to start stream server");
    }
}

// =====================================================
// 9. CAMERA INITIALIZATION
// =====================================================
bool initCamera() {
    camera_config_t config = {};

    config.ledc_channel = LEDC_CHANNEL_0;
    config.ledc_timer = LEDC_TIMER_0;

    config.pin_d0 = Y2_GPIO_NUM;
    config.pin_d1 = Y3_GPIO_NUM;
    config.pin_d2 = Y4_GPIO_NUM;
    config.pin_d3 = Y5_GPIO_NUM;
    config.pin_d4 = Y6_GPIO_NUM;
    config.pin_d5 = Y7_GPIO_NUM;
    config.pin_d6 = Y8_GPIO_NUM;
    config.pin_d7 = Y9_GPIO_NUM;

    config.pin_xclk = XCLK_GPIO_NUM;
    config.pin_pclk = PCLK_GPIO_NUM;
    config.pin_vsync = VSYNC_GPIO_NUM;
    config.pin_href = HREF_GPIO_NUM;

    config.pin_sccb_sda = SIOD_GPIO_NUM;
    config.pin_sccb_scl = SIOC_GPIO_NUM;

    config.pin_pwdn = PWDN_GPIO_NUM;
    config.pin_reset = RESET_GPIO_NUM;

    config.xclk_freq_hz = 20000000;

    // JPEG format for streaming
    config.pixel_format = PIXFORMAT_JPEG;

    // Resolution and quality
    config.frame_size = FRAMESIZE_QVGA;  // 320 x 240
    config.jpeg_quality = 19;             // Lower = higher quality; 19 keeps payload <= ~2.6 KiB under 5744B TCP_SND_BUF
    config.fb_count = 2;

    // Use PSRAM when available
    config.grab_mode = CAMERA_GRAB_LATEST;
    config.fb_location = CAMERA_FB_IN_PSRAM;

    esp_err_t err = esp_camera_init(&config);

    if (err != ESP_OK) {
        Serial.printf(
            "Camera init failed: 0x%x\n",
            err
        );

        return false;
    }

    sensor_t* s = esp_camera_sensor_get();

    if (s != NULL) {
        // Standard image adjustments
        s->set_brightness(s, 0);
        s->set_contrast(s, 0);
        s->set_saturation(s, 0);

        // Mirror/flip can be adjusted if needed
        s->set_hmirror(s, 0);
        s->set_vflip(s, 0);
    }

    Serial.println("Camera initialized successfully");

    return true;
}

// =====================================================
// 10. WIFI CONNECTION
// =====================================================
void connectWiFi() {
    WiFi.mode(WIFI_STA);
    WiFi.setSleep(false);

    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);

    Serial.print("Connecting to WiFi");

    unsigned long startTime = millis();

    while (WiFi.status() != WL_CONNECTED) {
        delay(500);
        Serial.print(".");

        if (millis() - startTime > 30000) {
            Serial.println("\nWiFi connection timeout");
            ESP.restart();
        }
    }

    Serial.println();
    Serial.println("WiFi connected");

    Serial.print("ESP32-CAM IP address: ");
    Serial.println(WiFi.localIP());
}

// =====================================================
// 11. SETUP
// =====================================================
void setup() {
    Serial.begin(115200);
    Serial.setDebugOutput(false);

    Serial.println();
    Serial.println("=================================");
    Serial.println("ESP32-CAM Driver Monitoring Stream");
    Serial.printf("Reset reason: %s (%d)\n",
                  resetReasonText(esp_reset_reason()),
                  static_cast<int>(esp_reset_reason()));
    Serial.println("=================================");

    // Keep flash LED off; blink built-in red LED (GPIO 33, active LOW) on boot
    pinMode(LED_GPIO_NUM, OUTPUT);
    digitalWrite(LED_GPIO_NUM, LOW);
    pinMode(STATUS_LED_GPIO, OUTPUT);
    digitalWrite(STATUS_LED_GPIO, HIGH);
    blinkCamLed(2, 100, 120);

    // Initialize LEDs, DFPlayer and non-blocking command queue.
    alertQueue = xQueueCreate(8, sizeof(AlertCommand));
    if (!alertQueue) {
        Serial.println("[ALERT] ERROR: queue initialization failed");
    }
    initAlertHardware();

    // Initialize camera
    if (!initCamera()) {
        Serial.println("Camera initialization error");
        delay(3000);
        ESP.restart();
    }

    // Connect to WiFi
    connectWiFi();

    // Start web and stream servers
    startCameraServer();
    startStreamServer();
    blinkCamLed(1, 250, 0);

    Serial.println();
    Serial.println("=================================");
    Serial.print("Web page: http://");
    Serial.println(WiFi.localIP());

    Serial.print("Stream URL: http://");
    Serial.print(WiFi.localIP());
    Serial.println(":81/stream");

    Serial.print("Capture URL: http://");
    Serial.print(WiFi.localIP());
    Serial.println("/capture");

    Serial.print("Alert status: http://");
    Serial.print(WiFi.localIP());
    Serial.println("/status");
    Serial.print("Alert POST: http://");
    Serial.print(WiFi.localIP());
    Serial.println("/alert?type=phone (X-PBL4-Audio-Key header required)");

    Serial.println("=================================");
    configureAudio();
}

// =====================================================
// 12. LOOP
// =====================================================
void loop() {
    // Keep warning LED & MP3 logic independent of MJPEG server task.
    updateAlerts();
    delay(10);
}
