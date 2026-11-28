// Calibration storage used by the ESP32-A sensor sketch.
#pragma once
#include <stdint.h>
#include <stddef.h>
#include <math.h>

static constexpr uint32_t CAL_MAGIC=0x444B4E34UL; // DKN4
struct CalData {
  uint32_t magic;
  float bias[3];
  float countsPerG[3];
  uint32_t hash;
};
static_assert(sizeof(CalData)==32,"calibration data layout must be 32 bytes");
inline uint32_t calChecksum(const CalData & c) {
  const uint8_t* p=reinterpret_cast<const uint8_t*>(&c);
  uint32_t h=2166136261UL;
  for(size_t i=0;i<offsetof(CalData,hash);i++){h ^= p[i];h *= 16777619UL;}
  return h;
}
inline bool validCal(const CalData & c) {
  if(c.magic!=CAL_MAGIC || c.hash!=calChecksum(c)) return false;
  for(int i=0;i<3;i++) if(!isfinite(c.bias[i]) || !isfinite(c.countsPerG[i]) ||
     fabsf(c.bias[i])>20000.0f || c.countsPerG[i]<5000.0f || c.countsPerG[i]>12500.0f) return false;
  return true;
}
