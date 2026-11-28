// Acquire the ESP32-A sensor streams using the dual-I2C hardware configuration.
/*
 DAIKIN v0.4.2 SINGLE-ESP32: MPU6500 + BME280 + NEO6M -> Raspberry Pi

 MPU driver and 100 Hz calibrated polling adapted from the proven
 DAIKIN_MPU6500_Frequency_v01.ino. Reads saved v0.6 NVS calibration.
 BME280 library readings adapted from Random Nerd Tutorials.
 Transport follows earlier DAIKIN_Team2_WiFi_TCP_v01:
 COBS + CRC16, 30-byte raw / 32-byte framed records over TCP port 3333.

 Pinout: MPU I2C0 SDA=21 SCL=22; BME/BMP I2C1 SDA=18 SCL=19.
 Both environmental and MPU sensors use 3V3 and GND local to ESP32 A.
 Do NOT bridge the ESP32 A and B regulated 3V3 outputs.
 GPS NEO-6M: breakout TX -> ESP32 GPIO27 (RX2); breakout RX -> GPIO14 (TX2, optional).
 GPS power: user-verified REGULATOR EQUIPPED breakout powered by USB VIN, GND common.
 Never connect bare NEO-6M chip to 5V or 5V UART directly to an ESP32 GPIO.
 One ESP32 uses two independent TCP connections to same Pi: binary sensors :3333,
 JSON GPS :3334. Both carry identical bootId and timestamps from same clock.
 NO HX711, NO strain gauge, NO CAN forwarding, NO camera capture.
 ESP32 Dev Module / ESP-WROOM-32; Arduino-ESP32 3.x.
 Dependencies: Adafruit BME280 / BMP280, Adafruit Unified Sensor, Adafruit BusIO, TinyGPSPlus by Mikal Hart, Preferences / Wire / WiFi.
 IMPORTANT: Wi-Fi password belongs only in secrets.h. NVS must NOT be erased.
 Measurement stays at 100 Hz; network sends bursts every ~250 ms.
 This is a bench integration, not an hour-long validated data logger.
*/
#include <Arduino.h>
#include <Wire.h>
#include "driver/gpio.h"
#include <Preferences.h>
#include <WiFi.h>
#include <WiFiClient.h>
#include <Adafruit_BME280.h>
#include <Adafruit_BMP280.h>
#include <TinyGPS++.h>
#include <math.h>
#include <stdint.h>
#include <initializer_list>
#include "calibration_store.h"
#include "secrets.h"

// Compatibility with the supplied secrets.h naming (also used by ESP32 B).
// Private Wi-Fi credentials remain in the local, unshared secrets.h file.
#ifndef DAIKIN_WIFI_SSID
#define DAIKIN_WIFI_SSID WIFI_SSID
#endif
#ifndef DAIKIN_WIFI_PASSWORD
#define DAIKIN_WIFI_PASSWORD WIFI_PASS
#endif
#ifndef DAIKIN_PI_IP
#define DAIKIN_PI_IP PI4_HOST
#endif
#ifndef DAIKIN_TCP_PORT
#define DAIKIN_TCP_PORT 3333
#endif

static constexpr int PIN_SDA = 21;  // MPU-6500: Wire / I2C controller 0
static constexpr int PIN_SCL = 22;
static constexpr int ENV_SDA = 18; // BME280/BMP280: separate I2C controller 1
static constexpr int ENV_SCL = 19;
static constexpr uint32_t I2C_CLOCK_HZ = 50000; // 50 kHz: validated dual-bus bench test
static constexpr uint32_t MPU_PERIOD_US = 10000;  // 100 Hz, unchanged
static constexpr uint32_t ENV_INTERVAL_MS = 2000; // BME280/BMP280 @ 0.5 Hz
static constexpr uint8_t GPS_RX_GPIO = 27; // ESP32 RX <- NEO6M TX
static constexpr uint8_t GPS_TX_GPIO = 14; // ESP32 TX -> NEO6M RX (optional)
static constexpr uint32_t GPS_BAUD = 9600;
static constexpr uint16_t GPS_TCP_PORT = 3334;
static constexpr uint32_t GPS_REPORT_MS = 1000; // receiver defaults to 1Hz
static constexpr uint32_t GPS_FRESH_MS = 2500;
static constexpr uint32_t GPS_TCP_RETRY_MS = 3000;

static constexpr uint32_t HEARTBEAT_MS = 1000;
static constexpr uint32_t RETRY_MS = 2000;
static constexpr uint16_t TCP_PORT = DAIKIN_TCP_PORT;
static constexpr uint16_t ID_ACCEL = 0x120;
static constexpr uint16_t ID_ENV = 0x1B0;
static constexpr uint16_t ID_STATUS = 0x080;
static constexpr uint8_t VERSION = 1;
static constexpr uint8_t FLAGS_REAL_SENSOR = 0; // old synthetic test used flag=1
static constexpr uint32_t QUEUE_DEPTH = 256; // unchanged from frozen baseline
static constexpr uint32_t TX_BATCH_PERIOD_MS = 250; // 4 bursts/sec; ~25 accel samples/burst
static constexpr uint16_t FRAMES_PER_WRITE = 128;    // one write usually holds ~103 frames
static constexpr size_t RAW_BYTES = 30;
static constexpr size_t WIRE_BYTES = 32;

struct Sample {
  uint16_t id;
  uint32_t stream_seq;
  uint32_t sample_us;
  uint8_t data[8];
};

static QueueHandle_t sampleQueue = nullptr;
static WiFiClient tcp;
static WiFiClient gpsTcp; // Dedicated socket, SAME ESP32:3334
static HardwareSerial gpsSerial(2);
static TinyGPSPlus gps;
static uint32_t gpsSeq = 0;
static volatile uint32_t gpsReportsSent = 0;
static volatile uint32_t gpsTcpErrors = 0;
static volatile uint32_t gpsSerialBytes = 0;

// Only networkTask accesses this buffer; avoid putting 4 kB on its task stack.
static uint8_t txBatch[FRAMES_PER_WRITE * WIRE_BYTES];
static IPAddress piIp;
static TwoWire envWire(1); // Independent from MPU on Wire (controller 0)
static Adafruit_BME280 bme;
static Adafruit_BMP280 bmp(&envWire);
static bool envIsBME = false;
static uint8_t envAddress = 0;
static uint8_t envChipId = 0;
// No shared I2C mutex: Wire and envWire are independent hardware controllers.
// Only accelTask uses Wire after setup; only envTask uses envWire after setup.
static CalData cal = {};
static uint8_t imuAddress = 0x68;
static uint8_t deviceId = 0;
static uint32_t bootId = 0;
static volatile bool netReady = false;
// Each counter has one writer; reading a 32-bit volatile counter is atomic on ESP32.
static volatile uint32_t accelSamples = 0, accelMissed = 0, accelI2cErrors = 0;
static volatile uint32_t envSamples = 0, envErrors = 0;
static volatile uint32_t samplesOffline = 0, queueDrops = 0;
static volatile uint32_t packetsSent = 0, txFailures = 0, connectFailures = 0;
static volatile uint32_t maxQueue = 0;
static volatile uint32_t burstsSent = 0, maxBurstFrames = 0;
static volatile uint32_t txLostSamples = 0, reconnectDiscardedSamples = 0;

static void put16(uint8_t* p, uint16_t v) {
  p[0] = uint8_t(v); p[1] = uint8_t(v >> 8);
}
static void put32(uint8_t* p, uint32_t v) {
  for (int i = 0; i < 4; ++i) p[i] = uint8_t(v >> (8 * i));
}
static uint16_t crc16(const uint8_t* data, size_t n) {
  uint16_t crc = 0xFFFF;
  for (size_t i = 0; i < n; ++i) {
    crc ^= uint16_t(data[i]) << 8;
    for (int b = 0; b < 8; ++b)
      crc = (crc & 0x8000U) ? uint16_t((crc << 1) ^ 0x1021U) : uint16_t(crc << 1);
  }
  return crc;
}
static size_t cobsEncode(const uint8_t* src, size_t n, uint8_t* out) {
  size_t wr = 1, codePos = 0;
  uint8_t code = 1;
  for (size_t i = 0; i < n; ++i) {
    if (src[i] == 0) {
      out[codePos] = code;
      codePos = wr++;
      code = 1;
    } else {
      out[wr++] = src[i];
      ++code;
      if (code == 0xFF) {
        out[codePos] = code;
        codePos = wr++;
        code = 1;
      }
    }
  }
  out[codePos] = code;
  return wr;
}

// ------------------- Proven MPU-6500 initialization -------------------
static bool writeReg(uint8_t reg, uint8_t value) {
  Wire.beginTransmission(imuAddress);
  Wire.write(reg);
  Wire.write(value);
  return Wire.endTransmission(true) == 0;
}
static bool readRegs(uint8_t reg, uint8_t* dst, uint8_t n) {
  Wire.beginTransmission(imuAddress);
  Wire.write(reg);
  if (Wire.endTransmission(false) != 0) return false;
  if (Wire.requestFrom(imuAddress, n, true) != n) return false;
  for (uint8_t i = 0; i < n; ++i) dst[i] = Wire.read();
  return true;
}
static bool discover() {
  const uint8_t candidates[] = {0x68, 0x69};
  for (uint8_t a : candidates) {
    imuAddress = a;
    uint8_t id = 0;
    if (readRegs(0x75, &id, 1)) {
      deviceId = id;
      Serial.printf("#WHO_AM_I,address=0x%02X,id=0x%02X\n", imuAddress, deviceId);
      return true;
    }
  }
  return false;
}
static bool initImu() {
  if (!discover()) return false;
  if (deviceId != 0x70 && deviceId != 0x68) return false;
  if (!writeReg(0x6B, 0x80)) return false;
  delay(110);
  if (!writeReg(0x6B, 0x01)) return false;
  if (!writeReg(0x6C, 0x00)) return false;
  delay(50);
  if (!writeReg(0x1A, 0x03)) return false;
  if (!writeReg(0x1C, 0x08)) return false; // +/-4 g
  if (deviceId == 0x70 && !writeReg(0x1D, 0x03)) return false; // accel LPF ~45 Hz
  if (!writeReg(0x19, 0x09)) return false; // 100 Hz sensor output
  uint8_t config = 0;
  return readRegs(0x1C, &config, 1) && (config & 0x18) == 0x08;
}
static bool readEnvChipId(uint8_t address, uint8_t &id) {
  envWire.beginTransmission(address);
  envWire.write(uint8_t(0xD0));
  if (envWire.endTransmission(false) != 0) return false;
  if (envWire.requestFrom(address, uint8_t(1), true) != 1) return false;
  id = envWire.read();
  return true;
}
static bool initEnvironment() {
  for (uint8_t addr : {uint8_t(0x76), uint8_t(0x77)}) {
    uint8_t id = 0;
    if (!readEnvChipId(addr, id)) continue;
    Serial.printf("#ENV_DETECTED,address=0x%02X,chip_id=0x%02X\n", addr, id);
    envAddress = addr;
    envChipId = id;
    if (id == 0x60) {
      if (!bme.begin(addr, &envWire)) continue;
      envIsBME = true;
      Serial.printf("#ENV_READY,type=BME280,address=0x%02X,humidity=YES,pressure=YES\n", addr);
      return true;
    }
    if (id == 0x58 || id == 0x56 || id == 0x57) {
      if (!bmp.begin(addr, id)) continue;
      envIsBME = false;
      Serial.printf("#ENV_READY,type=BMP280,address=0x%02X,humidity=NO,pressure=YES\n", addr);
      return true;
    }
    Serial.println("#ENV_UNKNOWN_ID,expected_BME=0x60_or_BMP=0x58");
  }
  return false;
}
static bool readRaw(int16_t raw[3]) {
  uint8_t b[6];
  if (!readRegs(0x3B, b, 6)) return false;
  for (int i = 0; i < 3; ++i)
    raw[i] = int16_t((uint16_t(b[i * 2]) << 8) | b[i * 2 + 1]);
  return true;
}
static bool loadCalibration() {
  Preferences pref;
  if (!pref.begin("dknmpu", true)) return false;
  bool ok = pref.getBytesLength("acc6v1") == sizeof(CalData);
  if (ok) pref.getBytes("acc6v1", &cal, sizeof(CalData));
  pref.end();
  return ok && validCal(cal);
}

// ----------- Nonblocking handoff to the network worker --------------
static void offerSample(const Sample& s) {
  // Preserve sample timing: never block acquisition on network operations.
  if (!netReady) { ++samplesOffline; return; }
  if (xQueueSend(sampleQueue, &s, 0) != pdTRUE) { ++queueDrops; return; }
  uint32_t count = uint32_t(uxQueueMessagesWaiting(sampleQueue));
  if (count > maxQueue) maxQueue = count;
}
static int16_t milliG(float g) {
  float scaled = roundf(g * 1000.0f);
  if (scaled > 32767.0f) scaled = 32767.0f;
  if (scaled < -32768.0f) scaled = -32768.0f;
  return int16_t(scaled);
}
static void accelTask(void*) {
  uint32_t nextUs = micros() + MPU_PERIOD_US;
  uint32_t sequence = 0;
  for (;;) {
    int32_t remaining = int32_t(nextUs - micros());
    if (remaining > 1600) { vTaskDelay(1); continue; }
    if (remaining > 0) { delayMicroseconds(80); continue; }
    const uint32_t now = micros();
    const uint32_t overdue = uint32_t(now - nextUs);
    if (overdue >= MPU_PERIOD_US) {
      uint32_t missed = overdue / MPU_PERIOD_US;
      sequence += missed;
      accelMissed += missed;
      nextUs += missed * MPU_PERIOD_US;
    }
    int16_t raw[3];
    // Dedicated MPU I2C bus: do not wait for environmental sensor reads.
    bool readOK = readRaw(raw);
    if (readOK) {
      Sample s{};
      s.id = ID_ACCEL;
      s.stream_seq = sequence;
      s.sample_us = micros(); // measured acquisition time, not nominal grid
      uint16_t clipped = 0;
      for (int i = 0; i < 3; ++i) {
        float g = (float(raw[i]) - cal.bias[i]) / cal.countsPerG[i];
        put16(s.data + i * 2, uint16_t(milliG(g)));
        if (raw[i] == INT16_MIN || raw[i] == INT16_MAX) clipped |= 1U << i;
      }
      put16(s.data + 6, clipped);
      offerSample(s);
      ++accelSamples;
    } else {
      ++accelI2cErrors;
    }
    ++sequence;
    nextUs += MPU_PERIOD_US;
  }
}
// Environment uses one 32-byte packet every two seconds.
// Payload: temperature 0.01 C (int16), humidity 0.01 % (uint16, 0xFFFF if BMP),
// pressure Pa (uint32, 0xFFFFFFFF if invalid). This is PROTOCOL v1 with ID 0x1B0.
static void envTask(void*) {
  vTaskDelay(pdMS_TO_TICKS(ENV_INTERVAL_MS));
  uint32_t sequence = 0;
  for (;;) {
    // Dedicated environmental I2C bus (envWire), independent of the MPU.
    float temperature = envIsBME ? bme.readTemperature() : bmp.readTemperature();
    float pressurePa = envIsBME ? bme.readPressure() : bmp.readPressure();
    float humidity = envIsBME ? bme.readHumidity() : NAN;
    const bool valid = isfinite(temperature) && isfinite(pressurePa) &&
      temperature > -50.0f && temperature < 100.0f &&
      pressurePa > 30000.0f && pressurePa < 120000.0f &&
      (!envIsBME || (isfinite(humidity) && humidity >= 0.0f && humidity <= 100.0f));
    Sample s{};
    s.id = ID_ENV;
    s.stream_seq = sequence++;
    s.sample_us = micros();
    if (valid) {
      put16(s.data, uint16_t(int16_t(lroundf(temperature * 100.0f))));
      put16(s.data + 2, envIsBME ? uint16_t(lroundf(humidity * 100.0f)) : 0xFFFFU);
      put32(s.data + 4, uint32_t(lroundf(pressurePa))); // pressure in Pascals
    } else {
      put16(s.data, 0x8000U);
      put16(s.data + 2, 0xFFFFU);
      put32(s.data + 4, 0xFFFFFFFFUL);
      ++envErrors;
    }
    offerSample(s);
    ++envSamples;
    vTaskDelay(pdMS_TO_TICKS(ENV_INTERVAL_MS));
  }
}
static void statusTask(void*) {
  uint32_t sequence = 0;
  for (;;) {
    vTaskDelay(pdMS_TO_TICKS(HEARTBEAT_MS));
    Sample s{};
    s.id = ID_STATUS;
    s.stream_seq = sequence++;
    s.sample_us = micros();
    put16(s.data, uint16_t(accelMissed));
    put16(s.data + 2, uint16_t(accelI2cErrors));
    put16(s.data + 4, uint16_t(queueDrops));
    put16(s.data + 6, uint16_t(envErrors));
    offerSample(s);
  }
}
static void frameEncode(const Sample& s, uint32_t frameSeq, uint8_t out[WIRE_BYTES]) {
  uint8_t raw[RAW_BYTES] = {};
  raw[0] = VERSION;
  raw[1] = FLAGS_REAL_SENSOR;
  put16(raw + 2, s.id);
  put32(raw + 4, bootId);
  put32(raw + 8, frameSeq);
  put32(raw + 12, s.stream_seq);
  put32(raw + 16, s.sample_us);
  for (int i = 0; i < 8; ++i) raw[20 + i] = s.data[i];
  put16(raw + 28, crc16(raw, 28));
  size_t used = cobsEncode(raw, RAW_BYTES, out);
  if (used + 1 == WIRE_BYTES) out[used] = 0;
}

// GPS receiver serial parsing is separate from 100Hz MPU and TCP sensor batching.
// Report time esp_ms and sensor time esp_us come from THIS SAME ESP32.
// fix_age_ms identifies the age of the latest decoded location, not its
// satellite RF measurement epoch, so matching is still approximate.
static volatile uint32_t lastGpsByteMs = 0;
static bool goodGpsUtc() {
  return gps.date.isValid() && gps.time.isValid() &&
    gps.date.year() >= 2024 && gps.date.year() <= 2035 &&
    gps.date.month() >= 1 && gps.date.month() <= 12 &&
    gps.date.day() >= 1 && gps.date.day() <= 31 &&
    gps.date.age() <= GPS_FRESH_MS && gps.time.age() <= GPS_FRESH_MS;
}
static void gpsNumber(char *dst, size_t len, double value, int digits, bool available) {
  if (available && isfinite(value)) snprintf(dst, len, "%.*f", digits, value);
  else snprintf(dst, len, "null");
}
static void gpsUnsigned(char *dst, size_t len, uint32_t value, bool available) {
  if (available) snprintf(dst, len, "%lu", (unsigned long)value);
  else snprintf(dst, len, "null");
}
static void emitGpsReport(uint32_t now) {
  const bool seen = gpsSerialBytes > 0 && gps.charsProcessed() > 0;
  const bool freshBytes = seen && uint32_t(now - lastGpsByteMs) < 3000;
  const bool fix = freshBytes && gps.location.isValid() &&
        gps.location.age() <= GPS_FRESH_MS && gps.satellites.isValid() &&
        gps.satellites.value() >= 4;
  char utc[32] = "null", lat[32], lon[32], alt[28], speed[28], course[28];
  char sats[20], hdop[20], age[20];
  if (freshBytes && goodGpsUtc()) {
    snprintf(utc, sizeof(utc), "\"%04d-%02d-%02dT%02d:%02d:%02dZ\"",
      gps.date.year(),gps.date.month(),gps.date.day(),
      gps.time.hour(),gps.time.minute(),gps.time.second());
  }
  gpsNumber(lat,sizeof(lat),gps.location.lat(),7,fix);
  gpsNumber(lon,sizeof(lon),gps.location.lng(),7,fix);
  gpsNumber(alt,sizeof(alt),gps.altitude.meters(),2,
        fix && gps.altitude.isValid() && gps.altitude.age() <= GPS_FRESH_MS);
  gpsNumber(speed,sizeof(speed),gps.speed.kmph(),2,
        fix && gps.speed.isValid() && gps.speed.age() <= GPS_FRESH_MS);
  gpsNumber(course,sizeof(course),gps.course.deg(),2,
        fix && gps.course.isValid() && gps.course.age() <= GPS_FRESH_MS);
  gpsUnsigned(sats,sizeof(sats),gps.satellites.value(),freshBytes && gps.satellites.isValid());
  gpsNumber(hdop,sizeof(hdop),gps.hdop.hdop(),2,freshBytes && gps.hdop.isValid());
  gpsUnsigned(age,sizeof(age),gps.location.age(),fix);
  char line[512];
  int n=snprintf(line,sizeof(line),
      "{\"type\":\"gps_v1\",\"boot_id\":%lu,\"seq\":%lu,\"esp_ms\":%lu,"
      "\"gps_utc\":%s,\"fix_valid\":%s,\"latitude\":%s,\"longitude\":%s,"
      "\"altitude_m\":%s,\"speed_kmph\":%s,\"course_deg\":%s,"
      "\"satellites\":%s,\"hdop\":%s,\"fix_age_ms\":%s,"
      "\"chars_processed\":%lu,\"failed_checksums\":%lu}\n",
      (unsigned long)bootId,(unsigned long)gpsSeq,(unsigned long)now,utc,
      fix?"true":"false",lat,lon,alt,speed,course,sats,hdop,age,
      (unsigned long)gps.charsProcessed(),(unsigned long)gps.failedChecksum());
  if (n <= 0 || n >= (int)sizeof(line)) { ++gpsTcpErrors; return; }
  size_t sent=gpsTcp.write((const uint8_t*)line,(size_t)n);
  if (sent == (size_t)n) ++gpsReportsSent;
  else { ++gpsTcpErrors; gpsTcp.stop(); }
}
static void gpsTask(void*) {
  uint32_t nextReportMs=millis()+GPS_REPORT_MS;
  uint32_t lastConnectAttempt=millis()-GPS_TCP_RETRY_MS;
  for (;;) {
    // Drain GNSS UART promptly, independently of sensor TCP traffic.
    uint16_t drained=0;
    while (gpsSerial.available() > 0 && drained < 512) {
      char c=(char)gpsSerial.read();
      lastGpsByteMs=millis();
      gps.encode(c);
      ++gpsSerialBytes;
      ++drained;
    }
    uint32_t now=millis();
    if (WiFi.status() != WL_CONNECTED) {
      gpsTcp.stop();
    } else if (!gpsTcp.connected() && uint32_t(now-lastConnectAttempt) >= GPS_TCP_RETRY_MS) {
      lastConnectAttempt=now;
      if (gpsTcp.connect(piIp,GPS_TCP_PORT,400)) {
        gpsTcp.setNoDelay(true);
        Serial.printf("#GPS_TCP_CONNECTED,Pi=%s,port=%u\n",piIp.toString().c_str(),GPS_TCP_PORT);
      }
    }
    if (int32_t(now-nextReportMs) >= 0) {
      nextReportMs=now+GPS_REPORT_MS;
      if (gpsTcp.connected()) emitGpsReport(now);
      ++gpsSeq;
    }
    vTaskDelay(pdMS_TO_TICKS(2));
  }
}

// networkTask is deliberately independent from the 100-Hz acquisition task.
// It drains a snapshot of the queue every 250 ms and writes it as a burst.
// Framing remains *unchanged*: a batch contains concatenated 32-byte packets.
// The Pi receiver can decode these using the existing streaming frame parser.
static void networkTask(void*) {
  uint32_t lastAttemptMs = 0;
  uint32_t nextBatchMs = 0;
  uint32_t frameSeq = 0;
  for (;;) {
    if (WiFi.status() != WL_CONNECTED) {
      netReady = false;
      tcp.stop();
      if (uint32_t(millis() - lastAttemptMs) >= RETRY_MS) {
        lastAttemptMs = millis();
        WiFi.reconnect();
      }
      vTaskDelay(pdMS_TO_TICKS(100));
      continue;
    }
    if (!tcp.connected()) {
      netReady = false;
      tcp.stop();
      if (uint32_t(millis() - lastAttemptMs) < RETRY_MS) {
        vTaskDelay(pdMS_TO_TICKS(100));
        continue;
      }
      lastAttemptMs = millis();
      if (!tcp.connect(piIp, TCP_PORT, 500)) {
        ++connectFailures;
        vTaskDelay(pdMS_TO_TICKS(100));
        continue;
      }
      // Retain previous behavior: do not replay stale samples after reconnect.
      uint32_t stale = uint32_t(uxQueueMessagesWaiting(sampleQueue));
      reconnectDiscardedSamples += stale;
      xQueueReset(sampleQueue);
      tcp.setNoDelay(true);
      nextBatchMs = millis() + TX_BATCH_PERIOD_MS;
      netReady = true;
      Serial.printf("#TCP_CONNECTED,ESP32_IP=%s,PI=%s,port=%u,upload_period_ms=%lu\n",
                    WiFi.localIP().toString().c_str(), piIp.toString().c_str(),
                    TCP_PORT, (unsigned long)TX_BATCH_PERIOD_MS);
    }
    // Do NOT send every time an item enters the queue.
    // Acquisition continues at 100 Hz, independently of this gate.
    if (int32_t(millis() - nextBatchMs) < 0) {
      vTaskDelay(pdMS_TO_TICKS(10));
      continue;
    }
    nextBatchMs = millis() + TX_BATCH_PERIOD_MS;
    uint32_t pending = uint32_t(uxQueueMessagesWaiting(sampleQueue));
    uint32_t framesInBurst = 0;
    while (pending > 0 && tcp.connected()) {
      uint16_t collected = 0;
      while (pending > 0 && collected < FRAMES_PER_WRITE) {
        Sample sample{};
        if (xQueueReceive(sampleQueue, &sample, 0) != pdTRUE) break;
        frameEncode(sample, frameSeq++, txBatch + size_t(collected) * WIRE_BYTES);
        ++collected;
        --pending;
      }
      if (!collected) break;
      const size_t totalBytes = size_t(collected) * WIRE_BYTES;
      size_t written = 0;
      while (written < totalBytes && tcp.connected()) {
        const size_t n = tcp.write(txBatch + written, totalBytes - written);
        if (n == 0 || n > totalBytes - written) {
          ++txFailures;
          break;
        }
        written += n;
      }
      if (written != totalBytes) {
        // Sending may have failed mid-packet. The receiver resynchronizes
        // with COBS, and subsequent sample sequence numbers expose lost data.
        txLostSamples += collected;
        netReady = false;
        tcp.stop();
        break;
      }
      packetsSent += collected;
      framesInBurst += collected;
    }
    if (framesInBurst) {
      ++burstsSent;
      if (framesInBurst > maxBurstFrames) maxBurstFrames = framesInBurst;
    }
  }
}

void setup() {
  Serial.begin(115200);
  delay(1000);
  Serial.println("#DAIKIN_SINGLE_ESP32_MPU_BME_NEO6M_v04_2");
  bootId = esp_random();
  if (!piIp.fromString(DAIKIN_PI_IP)) {
    Serial.println("#FATAL,bad_PI_IP_in_secrets_h");
    while (true) delay(2000);
  }
  // Use the exact independent I2C wiring proven on the breadboard.
  pinMode(PIN_SDA, INPUT_PULLUP);
  pinMode(PIN_SCL, INPUT_PULLUP);
  pinMode(ENV_SDA, INPUT_PULLUP);
  pinMode(ENV_SCL, INPUT_PULLUP);
  if (!Wire.begin(PIN_SDA, PIN_SCL, I2C_CLOCK_HZ)) {
    Serial.println("#FATAL,MPU_I2C_init_failed");
    while (true) delay(2000);
  }
  if (!envWire.begin(ENV_SDA, ENV_SCL, I2C_CLOCK_HZ)) {
    Serial.println("#FATAL,ENV_I2C_init_failed");
    while (true) delay(2000);
  }
  Wire.setTimeOut(30);
  envWire.setTimeOut(30);
  // The validated scanner explicitly enabled ESP32 internal pull-ups.
  // External 3.3V pull-ups remain preferable for long-term reliability.
  gpio_pullup_en((gpio_num_t)PIN_SDA);
  gpio_pullup_en((gpio_num_t)PIN_SCL);
  gpio_pullup_en((gpio_num_t)ENV_SDA);
  gpio_pullup_en((gpio_num_t)ENV_SCL);
  Serial.printf("#I2C_BUSES,MPU_SDA=%d,MPU_SCL=%d,ENV_SDA=%d,ENV_SCL=%d,clock_hz=%lu\n",
                PIN_SDA, PIN_SCL, ENV_SDA, ENV_SCL, (unsigned long)I2C_CLOCK_HZ);
  while (!initImu()) {
    Serial.println("#RETRY,MPU_sensor_initialization_failed");
    delay(2000);
  }
  if (!loadCalibration()) {
    Serial.println("#FATAL,calibration_missing_or_invalid;do_NOT_erase_NVS");
    while (true) delay(2000);
  }
  Serial.printf("#CAL_STATUS,VALID,MPU_ID=0x%02X,accelerometer_hz=100\n", deviceId);
  for (int i = 0; i < 3; ++i)
    Serial.printf("#CAL,%c,bias=%.3f,counts_per_g=%.3f\n",
                  char('X' + i), cal.bias[i], cal.countsPerG[i]);
  if (!initEnvironment()) {
    Serial.println("#FATAL,environment_sensor_missing_or_invalid_check_0x76_0x77");
    while (true) delay(2000);
  }
  Serial.println("#ENV,period_ms=2000,pressure_unit=Pa");
  sampleQueue = xQueueCreate(QUEUE_DEPTH, sizeof(Sample));
  if (!sampleQueue) {
    Serial.println("#FATAL,FreeRTOS_queue_creation_failed");
    while (true) delay(2000);
  }
  // Safe UART2 GPS, no flash writes, default NEO-6M 1 Hz / 9600 baud.
  gpsSerial.setRxBufferSize(2048);
  gpsSerial.begin(GPS_BAUD, SERIAL_8N1, GPS_RX_GPIO, GPS_TX_GPIO);
  Serial.println("#GPS_UART,baud=9600,RX_GPIO=27,TX_GPIO=14,receiver_rate_hz=1");
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.begin(DAIKIN_WIFI_SSID, DAIKIN_WIFI_PASSWORD);
  const bool tasksOk =
    xTaskCreatePinnedToCore(accelTask, "mpu100hz", 4096, nullptr, 3, nullptr, 1) == pdPASS &&
    xTaskCreatePinnedToCore(envTask, "bme280", 4096, nullptr, 1, nullptr, 0) == pdPASS &&
    xTaskCreatePinnedToCore(statusTask, "heartbeat", 3072, nullptr, 1, nullptr, 0) == pdPASS &&
    xTaskCreatePinnedToCore(networkTask, "tcp_sender", 5120, nullptr, 1, nullptr, 0) == pdPASS &&
    xTaskCreatePinnedToCore(gpsTask, "gps_uart_tcp", 6144, nullptr, 1, nullptr, 0) == pdPASS;
  if (!tasksOk) {
    Serial.println("#FATAL,FreeRTOS_task_creation_failed");
    while (true) delay(2000);
  }
  Serial.println("#READY,SINGLE_ESP32,PI_sensor_port=3333,PI_gps_port=3334,accel_hz=100,gps_hz=1,upload_period_ms=250");
}
void loop() {
  static uint32_t lastStatus = 0;
  if (uint32_t(millis() - lastStatus) >= 5000) {
    lastStatus = millis();
    Serial.printf("#STATUS,WiFi=%s,TCP=%s,accel=%lu,accel_missed=%lu,I2C_errors=%lu,"
                  "ENV=%lu,ENV_errors=%lu,sent=%lu,queue_depth=%lu,max_queue=%lu,"
                  "queue_drops=%lu,offline_samples=%lu,tx_fail=%lu,connect_fail=%lu,"
                  "bursts=%lu,max_burst_frames=%lu,tx_lost_samples=%lu,reconnect_discarded=%lu\n",
      WiFi.status() == WL_CONNECTED ? "OK" : "WAIT", netReady ? "OK" : "WAIT",
      (unsigned long)accelSamples, (unsigned long)accelMissed,
      (unsigned long)accelI2cErrors, (unsigned long)envSamples,
      (unsigned long)envErrors, (unsigned long)packetsSent,
      (unsigned long)uxQueueMessagesWaiting(sampleQueue), (unsigned long)maxQueue,
      (unsigned long)queueDrops, (unsigned long)samplesOffline,
      (unsigned long)txFailures, (unsigned long)connectFailures,
      (unsigned long)burstsSent, (unsigned long)maxBurstFrames,
      (unsigned long)txLostSamples, (unsigned long)reconnectDiscardedSamples);
  }
  static uint32_t lastGpsStatus = 0;
  if (uint32_t(millis() - lastGpsStatus) >= 5000) {
    lastGpsStatus = millis();
    Serial.printf("#GPS_STATUS,uart_chars=%lu,sats=%lu,hdop=%.2f,fix=%d,tcp=%d,reports=%lu,tx_errors=%lu\n",
       (unsigned long)gpsSerialBytes,(unsigned long)gps.satellites.value(),gps.hdop.hdop(),
       (int)(gps.location.isValid() && gps.location.age() < GPS_FRESH_MS),
       (int)gpsTcp.connected(),(unsigned long)gpsReportsSent,(unsigned long)gpsTcpErrors);
  }
  delay(100);
}
