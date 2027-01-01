#include "board.h"
#include "@CTL@.h"
#include <math.h>
#include <string.h>

const Sensor sensors[SENSOR_COUNT] = {
@SENSOR_ROWS@
};
const Trip trips[TRIP_COUNT] = {
@TRIP_ROWS@
};
const Pwm outputs[OUTPUT_COUNT] = {
@PWM_ROWS@
};

Firmware fw;
static @CTL@_t controller;
static uint32_t divider;
static float start_reference;
static bool saw_arm_low;

@CONVERSION@
void fw_init(void)
{
    memset(&fw, 0, sizeof fw);
    @CTL@_init(&controller);
    divider = 0;
    saw_arm_low = false;
}

void fw_fault(void)
{
    fw.mode = FAULT;
    fw.enable = false;
    memset(fw.duty, 0, sizeof fw.duty);
}

void fw_sample(const uint16_t raw[SENSOR_COUNT], bool arm, bool hardware_trip)
{
    if (hardware_trip || fw.mode == FAULT) {
        fw_fault();
        return;
    }
    for (unsigned i = 0; i < SENSOR_COUNT; ++i) {
        float value = raw[i] * sensors[i].units_per_code - sensors[i].zero;
        fw.value[i] = fw.mode == SELF_TEST ? value : fw.value[i] + sensors[i].alpha * (value - fw.value[i]);
    }
    for (unsigned i = 0; i < TRIP_COUNT; ++i) {
        const Trip *t = &trips[i];
        if (t->low ? raw[t->sensor] <= t->code : raw[t->sensor] >= t->code) {
            fw_fault();
            return;
        }
    }
    if (!arm || fw.mode == SELF_TEST) {
        if (fw.enable) @CTL@_init(&controller);
        fw.mode = WAIT;
        fw.enable = false;
        fw.steps = 0;
        fw.reference = 0;
        memset(fw.duty, 0, sizeof fw.duty);
        divider = 0;
        saw_arm_low = !arm;
        return;
    }
    if (!saw_arm_low) return;
    if (++divider < CONTROL_DIV) return;
    divider = 0;
    if (fw.mode == WAIT) {
        fw.mode = SOFT_START;
        start_reference = @START@;
    }

    float target = @TARGET@;
    if (fw.steps < SOFT_STEPS) ++fw.steps;
    if (fw.steps == SOFT_STEPS) {
        fw.mode = RUN;
        fw.reference = target;
    } else {
        fw.reference = start_reference + (target - start_reference) * (fw.steps * SOFT_INCREMENT);
    }
    @CTL@_in_t in;
@INPUTS@
    @CTL@_out_t out;
    @CTL@_step(&controller, &in, &out);
    float command[OUTPUT_COUNT] = { @COMMANDS@ };
    for (unsigned i = 0; i < OUTPUT_COUNT; ++i) {
        if (!isfinite(command[i])) {
            fw_fault();
            return;
        }
        fw.duty[i] = command[i] < outputs[i].min ? outputs[i].min :
                     command[i] > outputs[i].max ? outputs[i].max : command[i];
    }
    fw.enable = true;
}
