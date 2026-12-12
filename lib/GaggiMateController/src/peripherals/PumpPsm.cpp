#include "PumpPsm.h"
#include <algorithm>
#include <driver/timer.h>

namespace {
// Estimated PhotoMOS midpoint lag. Set to 0 to target the measured midpoint.
constexpr int ZC_COMPENSATION_US = 300;
constexpr unsigned ZC_FALLBACK_US = 350;
constexpr unsigned MIN_EDGE_US = 4000;
constexpr auto GROUP = TIMER_GROUP_1;
constexpr auto TIMER = TIMER_1;

struct ZcCalibration {
    uint8_t pin;
    uint32_t lastRise = 0;
    uint32_t lastFall = 0;
    unsigned rises = 0;
    bool pending = false;
    uint16_t widths[128]{};
    unsigned count = 0;

    static void onChange(void *arg) {
        auto &sample = *static_cast<ZcCalibration *>(arg);
        const uint32_t now = micros();
        const uint32_t elapsed = now - sample.lastRise;
        if (digitalRead(sample.pin)) {
            // A bounce just after a long high pulse can otherwise double the detected frequency.
            if (sample.rises && (elapsed < MIN_EDGE_US || now - sample.lastFall < 100))
                return;
            sample.lastRise = now;
            ++sample.rises;
            sample.pending = true;
        } else if (sample.pending) {
            // Apply the 4 ms noise filter only between rises, never across a pulse.
            sample.pending = false;
            sample.lastFall = now;
            if (elapsed >= 100 && elapsed <= 4600 && sample.count < std::size(sample.widths))
                sample.widths[sample.count++] = elapsed;
        }
    }

    unsigned medianUs() {
        if (rises < 40 || rises > 130 || count * 4 < rises * 3)
            return 0;
        std::sort(widths, widths + count);
        return (widths[(count - 1) / 2] + widths[count / 2]) / 2;
    }
};
} // namespace

void PumpPsm::begin() {
    pinMode(_controlPin, OUTPUT);
    digitalWrite(_controlPin, LOW);
    pinMode(_sensePin, INPUT_PULLUP);
    ZcCalibration sample{_sensePin};
    attachInterruptArg(_sensePin, ZcCalibration::onChange, &sample, CHANGE);
    delay(1000);
    detachInterrupt(_sensePin);

    _divider = sample.rises > 70 ? 2 : 1;
    const unsigned median = sample.medianUs();
    _delayUs = median ? std::clamp(static_cast<int>(median / 2) - ZC_COMPENSATION_US, 0, 2000) : ZC_FALLBACK_US;
    ESP_LOGI("DimmedPump", "Detected ZC frequency: %uHz, divider: %u, valid pulses: %u", sample.rises, _divider, sample.count);
    if (median)
        ESP_LOGI("DimmedPump", "ZC median: %u us, compensation: %d us, delay: %u us", median, ZC_COMPENSATION_US, _delayUs);
    else
        ESP_LOGW("DimmedPump", "ZC calibration failed, fallback delay: %u us", _delayUs);

    if (_delayUs) {
        timer_config_t config{};
        config.divider = TIMER_BASE_CLK / 1000000;
        config.counter_dir = TIMER_COUNT_UP;
        config.auto_reload = TIMER_AUTORELOAD_DIS;
        config.intr_type = TIMER_INTR_LEVEL;
        ESP_ERROR_CHECK(timer_init(GROUP, TIMER, &config));
        ESP_ERROR_CHECK(timer_set_counter_value(GROUP, TIMER, 0));
        ESP_ERROR_CHECK(timer_isr_callback_add(GROUP, TIMER, onAlarm, this, 0));
        ESP_ERROR_CHECK(timer_start(GROUP, TIMER));
    }

    attachInterruptArg(_sensePin, onEdge, this, RISING);
}

void PumpPsm::onEdge(void *arg) {
    auto &pump = *static_cast<PumpPsm *>(arg);
    const uint32_t now = micros();
    if (now - pump._lastEdgeUs < MIN_EDGE_US)
        return;
    pump._lastEdgeUs = now;
    if (pump._remaining) {
        --pump._remaining;
        return;
    }
    pump._remaining = pump._divider - 1;
    if (pump._delayUs) {
        const auto ticks = timer_group_get_counter_value_in_isr(GROUP, TIMER);
        timer_group_set_alarm_value_in_isr(GROUP, TIMER, ticks + pump._delayUs);
        timer_group_enable_alarm_in_isr(GROUP, TIMER);
    } else {
        pump.switchCycle();
    }
}

bool PumpPsm::onAlarm(void *arg) {
    static_cast<PumpPsm *>(arg)->switchCycle();
    return false;
}

void PumpPsm::switchCycle() {
    // Same pulse-skipping accumulator as gaggimate/PSM.Library, sampled at the switching instant.
    _accumulator += _power.load();
    const bool fire = _accumulator >= 100;
    if (fire)
        _accumulator -= 100;
    digitalWrite(_controlPin, fire ? HIGH : LOW);
}
