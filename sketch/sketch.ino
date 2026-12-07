#include <Arduino_RouterBridge.h>
#include <Arduino_LED_Matrix.h>
#include <vector>

// SEN0311 (A02YYUW) UART ultrasonic sensor on Serial1 (D0/D1), 9600 baud.
// Sensor TX (green wire) -> D0. Sensor RX (blue wire) selects the output mode
// and can be left unconnected or on D1. Each reading is a 4-byte frame:
// 0xFF, Data_H, Data_L, SUM  where distance_mm = Data_H * 256 + Data_L
// and SUM = (0xFF + Data_H + Data_L) & 0xFF.
#define SENSOR_SERIAL Serial1

const unsigned long NO_DATA_TIMEOUT_MS = 1000;

Arduino_LED_Matrix matrix;

const uint8_t FRAME_SIZE = 8 * 13;
uint8_t frame[FRAME_SIZE] = {0};

uint8_t buf[4];
uint8_t bufLen = 0;
unsigned long lastValidMillis = 0;

// Called from Python with a rendered 8x13 frame (values 0-7)
void draw(std::vector<uint8_t> newFrame) {
    size_t len = min(newFrame.size(), (size_t)FRAME_SIZE);
    memcpy(frame, newFrame.data(), len);
}

void setup() {
    matrix.begin();
    matrix.setGrayscaleBits(3);
    matrix.clear();

    SENSOR_SERIAL.begin(9600);

    Bridge.begin();
    Monitor.begin();
    Bridge.provide("draw", draw);
}

void readSensor() {
    while (SENSOR_SERIAL.available()) {
        uint8_t b = SENSOR_SERIAL.read();

        // Resync on the 0xFF header byte
        if (bufLen == 0 && b != 0xFF) {
            continue;
        }
        buf[bufLen++] = b;

        if (bufLen == 4) {
            bufLen = 0;
            uint8_t sum = (buf[0] + buf[1] + buf[2]) & 0xFF;
            if (sum != buf[3]) {
                continue;
            }
            int distanceMm = (buf[1] << 8) | buf[2];
            lastValidMillis = millis();
            Bridge.notify("distance", distanceMm);
        }
    }
}

void loop() {
    readSensor();

    // Tell Python every second while the sensor is not sending data
    if (millis() - lastValidMillis > NO_DATA_TIMEOUT_MS) {
        lastValidMillis = millis();
        Monitor.println("No data from SEN0311 - check wiring (sensor TX -> D0)");
        Bridge.notify("distance", -1);
    }

    matrix.draw(frame);
    delay(10);
}
