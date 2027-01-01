#ifndef CD_BOARD_H
#define CD_BOARD_H
#include <stdbool.h>
#include <stdint.h>

/* NUCLEO-G474RE, HSI16 -> PLL -> HCLK 170 MHz. ADC1 VREF+ = 3.3 V. */
#define SYSCLK_HZ 170000000u
#define PERIOD_TICKS @PERIOD@u
#define CONTROL_DIV @DIV@u
#define SOFT_STEPS @STEPS@u
#define SOFT_INCREMENT @INCREMENT@
#define DTG @DTG@u
#define SENSOR_COUNT @SENSORS@u
#define TRIP_COUNT @TRIPS@u
#define OUTPUT_COUNT @OUTPUTS@u

typedef struct {
    unsigned channel, sample_code;
    float units_per_code, zero, alpha;
} Sensor;
typedef struct {
    unsigned sensor, comp, dac, channel, select, code;
    bool low;
} Trip;
typedef struct {
    unsigned channel;
    bool complementary;
    float min, max;
} Pwm;
extern const Sensor sensors[SENSOR_COUNT];
extern const Trip trips[TRIP_COUNT];
extern const Pwm outputs[OUTPUT_COUNT];

typedef enum { SELF_TEST, WAIT, SOFT_START, RUN, FAULT } Mode;
typedef struct {
    Mode mode;
    float value[SENSOR_COUNT], duty[OUTPUT_COUNT], reference;
    uint32_t steps;
    bool enable;
} Firmware;
extern Firmware fw;
void fw_init(void);
void fw_fault(void);
void fw_sample(const uint16_t raw[SENSOR_COUNT], bool arm, bool hardware_trip);
#endif
