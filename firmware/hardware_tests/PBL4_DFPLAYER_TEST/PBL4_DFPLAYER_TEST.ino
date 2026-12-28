// Standalone DFPlayer Mini playback test for the AI Thinker ESP32-CAM.
// ESP32 IO14 -> DFPlayer RX; both boards must share GND.
// The speaker goes between SPK1 and SPK2 on the DFPlayer.
// The white LED on IO13 blinks while the ESP32 loop is running.

#include <HardwareSerial.h>

constexpr int DFPLAYER_TX_PIN = 14;
constexpr int HEARTBEAT_LED = 13;
constexpr uint32_t STARTUP_WAIT_MS = 4000;
constexpr uint8_t PLAY_BY_INDEX = 0x03;
constexpr uint8_t SET_VOLUME = 0x06;
constexpr uint8_t SELECT_DEVICE = 0x09;
constexpr uint8_t PLAY_MP3_FOLDER = 0x12;
constexpr uint8_t SD_DEVICE = 2;
constexpr uint8_t TEST_VOLUME = 18;

HardwareSerial dfplayer(1);

static void sendCommand(uint8_t command, uint16_t value) {
    const uint8_t high = static_cast<uint8_t>(value >> 8);
    const uint8_t low = static_cast<uint8_t>(value);
    const uint16_t checksum = static_cast<uint16_t>(0u - (0xFFu + 0x06u + command + high + low));
    const uint8_t frame[] = {
        0x7E, 0xFF, 0x06, command, 0x00, high, low,
        static_cast<uint8_t>(checksum >> 8), static_cast<uint8_t>(checksum), 0xEF
    };

    Serial.printf("[TX] command=0x%02X argument=%u\n",
                  static_cast<unsigned>(command), static_cast<unsigned>(value));
    Serial.flush();
    dfplayer.write(frame, sizeof(frame));
    Serial.println("[TX] UART write returned");
}

void setup() {
    Serial.begin(115200);
    pinMode(HEARTBEAT_LED, OUTPUT);
    digitalWrite(HEARTBEAT_LED, HIGH);

    Serial.println("[Ready] ESP32 is running. The white LED should blink.");
    Serial.println("[Ready] The first file on the SD card will be tried after 4 seconds.");
    Serial.println("[Ready] Then send 1 or 2 for the SD index, m for /mp3/0002.mp3.");
}

void loop() {
    const uint32_t now = millis();
    digitalWrite(HEARTBEAT_LED, (now / 500U) % 2 == 0 ? HIGH : LOW);
    if (now < STARTUP_WAIT_MS) {
        delay(10);
        return;
    }

    static bool started = false;
    if (!started) {
        started = true;
        Serial.println("[UART] Starting UART1 on IO14");
        Serial.flush();
        dfplayer.begin(9600, SERIAL_8N1, -1, DFPLAYER_TX_PIN);
        sendCommand(SELECT_DEVICE, SD_DEVICE);
        delay(250);
        sendCommand(SET_VOLUME, TEST_VOLUME);
        delay(100);
        Serial.println("[Test] Requesting the first file by SD index");
        sendCommand(PLAY_BY_INDEX, 1);
    }

    const int key = Serial.read();
    switch (key) {
        case '1':
        case '2':
            sendCommand(PLAY_BY_INDEX, static_cast<uint16_t>(key - '0'));
            break;
        case 'm':
        case 'M':
            sendCommand(PLAY_MP3_FOLDER, 2);
            break;
        default:
            delay(10);
            break;
    }
}
