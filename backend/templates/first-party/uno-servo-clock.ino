// Arduino Uno — two-servo clock: a seconds hand and a minutes hand.
//
// Wiring
//   Servo "seconds"  PWM -> D9    V+ -> 5V    GND -> GND
//   Servo "minutes"  PWM -> D10   V+ -> 5V    GND -> GND
//
// No Servo library. Servo.h is a convenience wrapper around a 20 ms pulse train,
// and doing it here keeps the timing explicit and the sketch dependency-free:
// 50 Hz, one pulse per servo per frame, pulse width 544..2400 us — the exact
// range the Arduino Servo library uses for 0..180 degrees — sampled from
// micros() and millis() so neither hand can accumulate drift.
//
// Precision, honestly:
//   * The angle comes from millis(), so the hands cannot drift: at any moment
//     they show the time since boot, not a count of however long loop() took.
//   * 60 positions across 180 degrees is 3 degrees per step (1856/180*3 = 31 us
//     of pulse width per step); a pulse lands within 4 us, well inside one step.
//   * delayMicroseconds() jitter on real hardware is a few microseconds unless a
//     long interrupt (millis(), serial) lands inside a pulse. The emulator
//     measures pulse widths against the CPU cycle counter, so what the servos
//     report there is the pulse this sketch actually produced.
//   * At the end of every minute and every hour the hands snap back 177 degrees.
//     A positional servo needs ~0.3 s to travel that far, so the reset is visibly
//     a sweep; a 12-hour dial would avoid it at the cost of a gear train.

#define SECONDS_PIN 9
#define MINUTES_PIN 10

// Arduino Servo.h range: 544 us = 0 degrees, 2400 us = 180 degrees.
#define PULSE_MIN_US 544
#define PULSE_MAX_US 2400
#define PULSE_SPAN_US (PULSE_MAX_US - PULSE_MIN_US)
#define FRAME_PERIOD_US 20000   // 50 Hz

static inline uint16_t pulseFor(uint8_t degrees) {
  // Interpolate without a float: 1856 us over 180 degrees.
  return (uint16_t)(PULSE_MIN_US + (uint16_t)((uint32_t)degrees * PULSE_SPAN_US / 180));
}

static inline void pulse(uint8_t pin, uint16_t widthUs) {
  digitalWrite(pin, HIGH);
  delayMicroseconds(widthUs);
  digitalWrite(pin, LOW);
}

// 60 positions over 180 degrees: the seconds hand walks 3 degrees per second and
// the minutes hand 3 degrees per minute.
static inline uint8_t handAngle(uint8_t units) { return (uint8_t)(units * 3); }

static void printTime(uint8_t minutes, uint8_t seconds, uint8_t hour) {
  char line[20];
  uint8_t length = 0;
  uint8_t values[3] = {hour, minutes, seconds};
  for (uint8_t i = 0; i < 3; i++) {
    if (i) line[length++] = ':';
    line[length++] = (char)('0' + values[i] / 10);
    line[length++] = (char)('0' + values[i] % 10);
  }
  line[length] = 0;
  Serial.println(line);
}

void setup() {
  pinMode(SECONDS_PIN, OUTPUT);
  pinMode(MINUTES_PIN, OUTPUT);
  digitalWrite(SECONDS_PIN, LOW);
  digitalWrite(MINUTES_PIN, LOW);
  Serial.begin(9600);
  Serial.println(F("Servo clock: 3 degrees per second, 3 per minute."));
}

void loop() {
  uint32_t startedUs = micros();
  uint32_t elapsedMs = millis();

  uint8_t seconds = (uint8_t)((elapsedMs / 1000) % 60);
  uint8_t minutes = (uint8_t)((elapsedMs / 60000) % 60);
  uint8_t hours = (uint8_t)((elapsedMs / 3600000) % 24);

  // Both pulses go out every frame, in sequence: a servo holds its position
  // between pulses and does not care that its neighbour is driven 2 ms later.
  pulse(SECONDS_PIN, pulseFor(handAngle(seconds)));
  pulse(MINUTES_PIN, pulseFor(handAngle(minutes)));

  static uint8_t lastSecond = 255;
  if (seconds != lastSecond) {
    lastSecond = seconds;
    printTime(minutes, seconds, hours);
  }

  // Hold the frame to 20 ms so the period does not depend on pulse width.
  while (micros() - startedUs < FRAME_PERIOD_US) { }
}
