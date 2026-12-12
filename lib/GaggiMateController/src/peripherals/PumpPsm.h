#pragma once

#include <Arduino.h>
#include <atomic>

class PumpPsm {
  public:
    PumpPsm(uint8_t sensePin, uint8_t controlPin) : _sensePin(sensePin), _controlPin(controlPin) {}
    void begin();
    void set(unsigned power) { _power = power > 100 ? 100 : power; }

  private:
    static void onEdge(void *arg);
    static bool onAlarm(void *arg);
    void switchCycle();

    const uint8_t _sensePin;
    const uint8_t _controlPin;
    std::atomic<unsigned> _power{0};
    unsigned _divider = 1;
    unsigned _delayUs = 0;
    uint32_t _lastEdgeUs = 0;
    unsigned _remaining = 0;
    unsigned _accumulator = 0;
};
