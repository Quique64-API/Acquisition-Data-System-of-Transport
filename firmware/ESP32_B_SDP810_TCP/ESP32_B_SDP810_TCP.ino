// Acquire differential pressure on ESP32-B and transmit readings over TCP.
// DAIKIN v0.4 STAGING - ESP32 B, SDP810 Pitot ONLY. No CAN, no HX711.
// Official Sensirion I2C SDP library: "Sensirion I2C SDP" in Arduino Manager.
// Copy secrets.h.example to secrets.h and edit it before compiling.
#include <Arduino.h>
#include <Wire.h>
#include <WiFi.h>
#include <SensirionI2CSdp.h>
#include "secrets.h"

constexpr uint8_t PIN_SDA = 21;
constexpr uint8_t PIN_SCL = 22;
constexpr uint16_t SERVER_PORT = 3335;  // Dedicated listener on Pi4
constexpr uint32_t SAMPLE_INTERVAL_MS = 100; // 10 Hz initial test
constexpr float AIR_DENSITY_KG_M3 = 1.20f; // preliminary approximation

SensirionI2CSdp sdp;
WiFiClient client;
uint32_t lastSample = 0;
uint32_t lastConnectAttempt = 0;
uint32_t seq = 0;

void setup() {
  Serial.begin(115200);
  delay(500);
  Serial.println("#DAIKIN_ESP32_B_SDP810_TCP_v04_STAGING");
  Wire.begin(PIN_SDA, PIN_SCL);
  Wire.setClock(100000);
  sdp.begin(Wire, SDP8XX_I2C_ADDRESS_0);  // SDP810-500Pa = 0x25
  sdp.stopContinuousMeasurement();
  delay(20);
  uint16_t error = sdp.startContinuousMeasurementWithDiffPressureTCompAndAveraging();
  if (error) Serial.printf("#SDP_INIT_ERROR=%u\n", error);
  else Serial.println("#SDP_CONTINUOUS_READY");

  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
}

void loop() {
  if (WiFi.status() != WL_CONNECTED) {
    static uint32_t lastWifiAttempt = 0;
    if (millis() - lastWifiAttempt > 10000) {
      WiFi.disconnect();
      WiFi.begin(WIFI_SSID, WIFI_PASS);
      lastWifiAttempt = millis();
    }
  } else if (!client.connected() && millis() - lastConnectAttempt > 3000) {
    lastConnectAttempt = millis();
    client.stop();
    client.connect(PI4_HOST, SERVER_PORT, 1000);
  }

  uint32_t now = millis();
  if (now - lastSample >= SAMPLE_INTERVAL_MS) {
    lastSample = now;
    float dpPa = NAN, tempC = NAN;
    uint16_t err = sdp.readMeasurement(dpPa, tempC);
    if (err == 0 && isfinite(dpPa) && isfinite(tempC)) {
      // Pitot convention: total port minus static port, zero-clamped.
      // Pressure hoses and static offset must be checked physically.
      float speed = sqrtf(2.0f * fmaxf(dpPa, 0.0f) / AIR_DENSITY_KG_M3);
      ++seq;
      char line[230];
      int count = snprintf(line, sizeof(line),
          "{\"node\":\"B\",\"kind\":\"pitot\",\"seq\":%lu,"
          "\"uptime_ms\":%lu,\"dp_pa\":%.3f,\"temp_c\":%.3f,"
          "\"airspeed_mps\":%.4f,\"status\":\"OK\"}\n",
          (unsigned long)seq, (unsigned long)now, dpPa, tempC, speed);
      if (count > 0 && count < (int)sizeof(line)) {
        Serial.print(line);
        if (client.connected()) client.print(line);
      }
    } else {
      Serial.printf("#SDP_READ_ERROR=%u\n", err);
    }
  }
  delay(1);
}
