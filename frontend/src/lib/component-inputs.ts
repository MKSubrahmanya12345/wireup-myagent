/**
 * Interactive runtime input & sensor control definitions for all WireUp components.
 *
 * Pure TypeScript module (no Vite/DOM globals) so both the studio UI and Node
 * unit tests share one canonical specification for ranges, defaults, log-scale
 * curves, presets, and keyboard bindings.
 */

export const LOG_SLIDER_STEPS = 1000

/**
 * Logarithmic slider position (0..LOG_SLIDER_STEPS) -> physical value (min..max).
 * Position 0 lands on `min` and `LOG_SLIDER_STEPS` lands on `max`, giving smooth
 * travel in the low decades where photoresistors/photodiodes switch thresholds.
 */
export function logSliderToValue(pos: number, min: number, max: number): number {
  const clamped = Math.min(Math.max(pos, 0), LOG_SLIDER_STEPS) / LOG_SLIDER_STEPS
  const span = max - min
  return Math.round(min + Math.pow(10, clamped * Math.log10(span + 1)) - 1)
}

/** Inverse of `logSliderToValue`: physical value (min..max) -> slider position (0..LOG_SLIDER_STEPS). */
export function logValueToSlider(value: number, min: number, max: number): number {
  const span = max - min
  if (span <= 0) return 0
  const v = Math.min(Math.max(value, min), max) - min
  return Math.round((Math.log10(v + 1) / Math.log10(span + 1)) * LOG_SLIDER_STEPS)
}

export type ValueFormat = 'int' | 'decimal1' | 'decimal2' | 'decimal4' | 'hex8'

export function formatControlNumber(value: number, format: ValueFormat = 'int'): string {
  if (!Number.isFinite(value)) return '0'
  switch (format) {
    case 'decimal1':
      return value.toFixed(1)
    case 'decimal2':
      return value.toFixed(2)
    case 'decimal4':
      return value.toFixed(4)
    case 'hex8':
      return `0x${(Math.round(value) & 0xff).toString(16).toUpperCase().padStart(2, '0')}`
    case 'int':
    default:
      return String(Math.round(value))
  }
}

export interface SliderInputControl {
  type: 'slider'
  key: string
  /** Component property key when different from `key` (e.g. `irAddress` for `address`). */
  propertyKey?: string
  label: string
  min: number
  max: number
  step: number
  unit: string
  defaultValue: number
  scale?: 'log'
  format?: ValueFormat
  section?: string
  /** Dispatch `'input'` DOM event on element in addition to SensorUpdateRegistry. */
  elementInputEvent?: boolean
}

export interface ToggleInputControl {
  type: 'toggle'
  key: string
  propertyKey?: string
  label: string
  onLabel?: string
  offLabel?: string
  defaultValue: number | boolean
  /** Dispatch `'change'` & `'input'` DOM events on element when toggled. */
  elementChangeEvent?: boolean
}

export interface ActionButtonControl {
  type: 'button'
  key: string
  label: string
  /** SensorUpdateRegistry values to dispatch when clicked. */
  values?: Record<string, number | boolean>
  /** Optional custom DOM event to fire on the element (e.g. `rotate-cw`, `rotate-ccw`). */
  domEvent?: {
    name: string
    count?: number
    detail?: Record<string, unknown>
  }
  section?: string
}

export interface HoldButtonControl {
  type: 'hold-button'
  key: string
  label: string
  pressEvent: string
  releaseEvent: string
  supportsKeyBinding?: boolean
  section?: string
}

export interface Dip8InputControl {
  type: 'dip8'
  key: 'values'
  label: string
  defaultValues: number[]
}

export interface KeypadInputControl {
  type: 'keypad'
  key: 'keypad'
  label: string
  keys: string[]
}

export interface PresetGridControl {
  type: 'preset-grid'
  key: string
  label: string
  columns?: number
  presets: Array<{
    label: string
    values?: Record<string, number | boolean>
    domEvent?: {
      name: string
      detail?: Record<string, unknown>
      releaseEvent?: string
    }
    dialDigit?: number
  }>
}

export type ComponentInputControl =
  | SliderInputControl
  | ToggleInputControl
  | ActionButtonControl
  | HoldButtonControl
  | Dip8InputControl
  | KeypadInputControl
  | PresetGridControl

export interface ComponentInputSection {
  id: string
  label: string
  icon: string
}

export interface ComponentInputDef {
  title: string
  subtitle?: string
  /**
   * True when the Wokwi element has NO built-in knob/button pointer interaction,
   * so clicking anywhere on the part body while running opens the control panel.
   * Parts with native SVG pointer controls (potentiometer, pushbutton, switches,
   * keypad, joystick, rotary encoder, IR remote) keep direct SVG interaction on
   * click and open the panel via their live-controls badge or the Inputs bar.
   */
  clickOpensPanelDuringRun: boolean
  sections?: ComponentInputSection[]
  controls: ComponentInputControl[]
}

/** Standard NEC key codes matching `@wokwi/elements` `<wokwi-ir-remote>`. */
export const WOKWI_IR_REMOTE_KEYS: ReadonlyArray<{ label: string; code: number }> = [
  { label: 'PWR', code: 0xa2 },
  { label: 'MENU', code: 0xe2 },
  { label: 'TEST', code: 0x22 },
  { label: '+', code: 0x02 },
  { label: 'BACK', code: 0xc2 },
  { label: 'PREV', code: 0xe0 },
  { label: 'PLAY', code: 0xa8 },
  { label: 'NEXT', code: 0x90 },
  { label: '0', code: 0x68 },
  { label: '−', code: 0x98 },
  { label: 'C', code: 0xb0 },
  { label: '1', code: 0x30 },
  { label: '2', code: 0x18 },
  { label: '3', code: 0x7a },
  { label: '4', code: 0x10 },
  { label: '5', code: 0x38 },
  { label: '6', code: 0x5a },
  { label: '7', code: 0x42 },
  { label: '8', code: 0x4a },
  { label: '9', code: 0x52 },
]

export const COMPONENT_INPUTS: Record<string, ComponentInputDef> = {
  // ── Temperature, Humidity & Barometric Sensors ─────────────────────────────
  dht22: {
    title: 'DHT22 Temperature & Humidity',
    subtitle: 'Digital single-wire sensor',
    clickOpensPanelDuringRun: true,
    controls: [
      {
        type: 'slider',
        key: 'temperature',
        label: 'Temperature',
        min: -40,
        max: 80,
        step: 0.5,
        unit: '°C',
        defaultValue: 25,
        format: 'decimal1',
      },
      {
        type: 'slider',
        key: 'humidity',
        label: 'Humidity',
        min: 0,
        max: 100,
        step: 0.5,
        unit: '%',
        defaultValue: 50,
        format: 'decimal1',
      },
    ],
  },

  'ntc-temperature-sensor': {
    title: 'NTC Temperature Sensor',
    subtitle: 'Analog β-thermistor divider',
    clickOpensPanelDuringRun: true,
    controls: [
      {
        type: 'slider',
        key: 'temperature',
        label: 'Temperature',
        min: -40,
        max: 125,
        step: 0.5,
        unit: '°C',
        defaultValue: 25,
        format: 'decimal1',
      },
    ],
  },

  bmp280: {
    title: 'BMP280 Pressure & Temperature',
    subtitle: 'I2C barometric sensor',
    clickOpensPanelDuringRun: true,
    controls: [
      {
        type: 'slider',
        key: 'temperature',
        label: 'Temperature',
        min: -40,
        max: 85,
        step: 0.5,
        unit: '°C',
        defaultValue: 24,
        format: 'decimal1',
      },
      {
        type: 'slider',
        key: 'pressure',
        label: 'Pressure',
        min: 300,
        max: 1100,
        step: 0.25,
        unit: 'hPa',
        defaultValue: 1013.25,
        format: 'decimal2',
      },
    ],
  },

  ds3231: {
    title: 'DS3231 RTC Temperature',
    subtitle: 'I2C real-time clock die temp',
    clickOpensPanelDuringRun: true,
    controls: [
      {
        type: 'slider',
        key: 'temperature',
        label: 'Temperature',
        min: -40,
        max: 85,
        step: 0.25,
        unit: '°C',
        defaultValue: 25,
        format: 'decimal2',
      },
    ],
  },

  mpu6050: {
    title: 'MPU6050 6-Axis IMU',
    subtitle: 'I2C accelerometer, gyroscope & temp',
    clickOpensPanelDuringRun: true,
    sections: [
      { id: 'accel', label: 'Acceleration', icon: '↗' },
      { id: 'gyro', label: 'Rotation', icon: '↻' },
      { id: 'temp', label: 'Temperature', icon: '🌡' },
    ],
    controls: [
      { type: 'slider', key: 'accelX', label: 'X', min: -16, max: 16, step: 0.01, unit: 'g', defaultValue: 0, format: 'decimal2', section: 'accel' },
      { type: 'slider', key: 'accelY', label: 'Y', min: -16, max: 16, step: 0.01, unit: 'g', defaultValue: 0, format: 'decimal2', section: 'accel' },
      { type: 'slider', key: 'accelZ', label: 'Z', min: -16, max: 16, step: 0.01, unit: 'g', defaultValue: 1, format: 'decimal2', section: 'accel' },
      { type: 'slider', key: 'gyroX', label: 'X', min: -2000, max: 2000, step: 1, unit: '°/s', defaultValue: 0, format: 'int', section: 'gyro' },
      { type: 'slider', key: 'gyroY', label: 'Y', min: -2000, max: 2000, step: 1, unit: '°/s', defaultValue: 0, format: 'int', section: 'gyro' },
      { type: 'slider', key: 'gyroZ', label: 'Z', min: -2000, max: 2000, step: 1, unit: '°/s', defaultValue: 0, format: 'int', section: 'gyro' },
      { type: 'slider', key: 'temp', label: 'Die Temp', min: -40, max: 85, step: 0.5, unit: '°C', defaultValue: 24, format: 'decimal1', section: 'temp' },
      {
        type: 'preset-grid',
        key: 'imu-presets',
        label: 'Attitude Presets',
        columns: 3,
        presets: [
          { label: 'Flat (0,0,1g)', values: { accelX: 0, accelY: 0, accelZ: 1, gyroX: 0, gyroY: 0, gyroZ: 0 } },
          { label: 'Tilt Left', values: { accelX: -0.71, accelY: 0, accelZ: 0.71 } },
          { label: 'Tilt Right', values: { accelX: 0.71, accelY: 0, accelZ: 0.71 } },
        ],
      },
    ],
  },

  // ── Distance, Light, Motion, Gas, Flame, Sound & Biometric Sensors ────────
  'hc-sr04': {
    title: 'HC-SR04 Ultrasonic Distance',
    subtitle: 'TRIG / ECHO time-of-flight',
    clickOpensPanelDuringRun: true,
    controls: [
      {
        type: 'slider',
        key: 'distance',
        label: 'Distance',
        min: 2,
        max: 400,
        step: 1,
        unit: 'cm',
        defaultValue: 10,
        format: 'int',
      },
    ],
  },

  'photoresistor-sensor': {
    title: 'Photoresistor (LDR)',
    subtitle: 'Logarithmic ambient illumination',
    clickOpensPanelDuringRun: true,
    controls: [
      {
        type: 'slider',
        key: 'lux',
        label: 'Illumination',
        min: 0,
        max: 1000,
        step: 1,
        unit: 'lux',
        defaultValue: 500,
        scale: 'log',
        format: 'int',
      },
    ],
  },

  photodiode: {
    title: 'Photodiode',
    subtitle: 'Reverse-biased optical current',
    clickOpensPanelDuringRun: true,
    controls: [
      {
        type: 'slider',
        key: 'lux',
        label: 'Illumination',
        min: 0,
        max: 1000,
        step: 1,
        unit: 'lux',
        defaultValue: 500,
        scale: 'log',
        format: 'int',
      },
    ],
  },

  'pir-motion-sensor': {
    title: 'PIR Motion Sensor',
    subtitle: '3-second HIGH motion pulse on OUT',
    clickOpensPanelDuringRun: true,
    controls: [
      {
        type: 'button',
        key: 'trigger',
        label: 'Simulate Motion Pulse',
        values: { trigger: true },
      },
    ],
  },

  'gas-sensor': {
    title: 'MQ Gas Sensor',
    subtitle: 'Analog AOUT concentration level',
    clickOpensPanelDuringRun: true,
    controls: [
      {
        type: 'slider',
        key: 'gasLevel',
        label: 'Gas Level',
        min: 0,
        max: 1023,
        step: 1,
        unit: '',
        defaultValue: 100,
        format: 'int',
      },
    ],
  },

  'flame-sensor': {
    title: 'IR Flame Sensor',
    subtitle: 'Inverse AOUT voltage (0 = none, 1023 = max)',
    clickOpensPanelDuringRun: true,
    controls: [
      {
        type: 'slider',
        key: 'intensity',
        label: 'Flame Intensity',
        min: 0,
        max: 1023,
        step: 1,
        unit: '',
        defaultValue: 0,
        format: 'int',
      },
    ],
  },

  'big-sound-sensor': {
    title: 'Sound Sensor (FC-04)',
    subtitle: 'Analog microphone level',
    clickOpensPanelDuringRun: true,
    controls: [
      {
        type: 'slider',
        key: 'soundLevel',
        label: 'Sound Level',
        min: 0,
        max: 1023,
        step: 1,
        unit: '',
        defaultValue: 512,
        format: 'int',
      },
    ],
  },

  'small-sound-sensor': {
    title: 'Sound Sensor (KY-038)',
    subtitle: 'Analog microphone level',
    clickOpensPanelDuringRun: true,
    controls: [
      {
        type: 'slider',
        key: 'soundLevel',
        label: 'Sound Level',
        min: 0,
        max: 1023,
        step: 1,
        unit: '',
        defaultValue: 512,
        format: 'int',
      },
    ],
  },

  'heart-beat-sensor': {
    title: 'Heart Beat Sensor (KY-039)',
    subtitle: 'Optical PPG waveform & digital pulse',
    clickOpensPanelDuringRun: true,
    controls: [
      {
        type: 'slider',
        key: 'bpm',
        label: 'Heart Rate',
        min: 30,
        max: 220,
        step: 1,
        unit: 'BPM',
        defaultValue: 72,
        format: 'int',
      },
    ],
  },

  // ── Load Cell, Tilt, Infrared & GPS ───────────────────────────────────────
  hx711: {
    title: 'HX711 Load Cell',
    subtitle: '24-bit strain-gauge ADC',
    clickOpensPanelDuringRun: true,
    controls: [
      {
        type: 'slider',
        key: 'weight',
        label: 'Weight',
        min: -5000,
        max: 5000,
        step: 1,
        unit: 'g',
        defaultValue: 100,
        format: 'int',
      },
      {
        type: 'preset-grid',
        key: 'weight-presets',
        label: 'Quick Weights',
        columns: 4,
        presets: [
          { label: '0 g (Tare)', values: { weight: 0 } },
          { label: '100 g', values: { weight: 100 } },
          { label: '500 g', values: { weight: 500 } },
          { label: '1000 g', values: { weight: 1000 } },
        ],
      },
    ],
  },

  'tilt-switch': {
    title: 'Tilt Switch',
    subtitle: 'Toggles OUT between LOW (upright) & HIGH (tilted)',
    clickOpensPanelDuringRun: true,
    controls: [
      {
        type: 'button',
        key: 'toggle',
        label: 'Toggle Tilt State',
        values: { toggle: true },
      },
    ],
  },

  'ir-receiver': {
    title: 'IR Receiver (NEC 38 kHz)',
    subtitle: 'Transmit NEC frames onto DAT',
    clickOpensPanelDuringRun: true,
    controls: [
      {
        type: 'slider',
        key: 'address',
        propertyKey: 'irAddress',
        label: 'Address',
        min: 0,
        max: 255,
        step: 1,
        unit: '',
        defaultValue: 0,
        format: 'hex8',
      },
      {
        type: 'slider',
        key: 'command',
        propertyKey: 'irCommand',
        label: 'Command',
        min: 0,
        max: 255,
        step: 1,
        unit: '',
        defaultValue: 0x45,
        format: 'hex8',
      },
      {
        type: 'button',
        key: 'send',
        label: 'Send NEC Frame',
        values: { send: true },
      },
      {
        type: 'preset-grid',
        key: 'ir-keys',
        label: 'Handset Keys (transmit immediately)',
        columns: 4,
        presets: WOKWI_IR_REMOTE_KEYS.map(item => ({
          label: item.label,
          values: { command: item.code, send: true },
        })),
      },
    ],
  },

  'ir-remote': {
    title: 'IR Remote Handset',
    subtitle: 'Wireless NEC infrared transmitter',
    clickOpensPanelDuringRun: false,
    controls: [
      {
        type: 'slider',
        key: 'irAddress',
        label: 'Address',
        min: 0,
        max: 255,
        step: 1,
        unit: '',
        defaultValue: 0,
        format: 'hex8',
      },
      {
        type: 'preset-grid',
        key: 'remote-keys',
        label: 'Transmit Button',
        columns: 4,
        presets: WOKWI_IR_REMOTE_KEYS.map(item => ({
          label: item.label,
          domEvent: {
            name: 'button-press',
            detail: { irCode: item.code },
            releaseEvent: 'button-release',
          },
        })),
      },
    ],
  },

  'gps-neo6m': {
    title: 'GPS NEO-6M Receiver',
    subtitle: '9600-baud NMEA stream on TX',
    clickOpensPanelDuringRun: true,
    controls: [
      {
        type: 'slider',
        key: 'lat',
        label: 'Latitude',
        min: -90,
        max: 90,
        step: 0.0001,
        unit: '°',
        defaultValue: 40.4168,
        format: 'decimal4',
      },
      {
        type: 'slider',
        key: 'lng',
        label: 'Longitude',
        min: -180,
        max: 180,
        step: 0.0001,
        unit: '°',
        defaultValue: -3.7038,
        format: 'decimal4',
      },
      {
        type: 'slider',
        key: 'altitude',
        label: 'Altitude',
        min: -100,
        max: 9000,
        step: 1,
        unit: 'm',
        defaultValue: 667,
        format: 'int',
      },
      {
        type: 'slider',
        key: 'speed',
        label: 'Speed',
        min: 0,
        max: 200,
        step: 0.5,
        unit: 'kn',
        defaultValue: 0,
        format: 'decimal1',
      },
    ],
  },

  // ── Manual & Electromechanical Input Controls ─────────────────────────────
  potentiometer: {
    title: 'Rotary Potentiometer',
    subtitle: 'Drag knob on canvas or set exact ADC value',
    clickOpensPanelDuringRun: false,
    controls: [
      {
        type: 'slider',
        key: 'value',
        label: 'Position',
        min: 0,
        max: 1023,
        step: 1,
        unit: '',
        defaultValue: 0,
        format: 'int',
        elementInputEvent: true,
      },
    ],
  },

  'slide-potentiometer': {
    title: 'Slide Potentiometer',
    subtitle: 'Drag slider on canvas or set exact travel %',
    clickOpensPanelDuringRun: false,
    controls: [
      {
        type: 'slider',
        key: 'value',
        label: 'Travel',
        min: 0,
        max: 100,
        step: 1,
        unit: '%',
        defaultValue: 0,
        format: 'int',
        elementInputEvent: true,
      },
    ],
  },

  'analog-joystick': {
    title: 'Analog 2-Axis Joystick',
    subtitle: 'Hold arbitrary X/Y position & SEL switch',
    clickOpensPanelDuringRun: false,
    controls: [
      {
        type: 'slider',
        key: 'xAxis',
        label: 'X Axis (VERT)',
        min: -512,
        max: 512,
        step: 1,
        unit: '',
        defaultValue: 0,
        format: 'int',
      },
      {
        type: 'slider',
        key: 'yAxis',
        label: 'Y Axis (HORZ)',
        min: -512,
        max: 512,
        step: 1,
        unit: '',
        defaultValue: 0,
        format: 'int',
      },
      {
        type: 'preset-grid',
        key: 'joy-presets',
        label: 'Quick Stick Positions',
        columns: 3,
        presets: [
          { label: 'Center (0,0)', values: { xAxis: 0, yAxis: 0 } },
          { label: 'Full Up', values: { xAxis: 0, yAxis: 512 } },
          { label: 'Full Down', values: { xAxis: 0, yAxis: -512 } },
        ],
      },
      {
        type: 'hold-button',
        key: 'sel',
        label: 'Thumb Switch (SEL)',
        pressEvent: 'button-press',
        releaseEvent: 'button-release',
      },
    ],
  },

  'ky-040': {
    title: 'KY-040 Rotary Encoder',
    subtitle: 'Quadrature CLK/DT detents & shaft button',
    clickOpensPanelDuringRun: false,
    controls: [
      {
        type: 'button',
        key: 'ccw',
        label: '↺ Step Counter-Clockwise',
        domEvent: { name: 'rotate-ccw', count: 1 },
      },
      {
        type: 'button',
        key: 'cw',
        label: '↻ Step Clockwise',
        domEvent: { name: 'rotate-cw', count: 1 },
      },
      {
        type: 'hold-button',
        key: 'sw',
        label: 'Shaft Switch (SW)',
        pressEvent: 'button-press',
        releaseEvent: 'button-release',
      },
    ],
  },

  pushbutton: {
    title: 'Tactile Pushbutton',
    subtitle: 'Click on canvas, hold/latch here, or bind a key',
    clickOpensPanelDuringRun: false,
    controls: [
      {
        type: 'hold-button',
        key: 'press',
        label: 'Pushbutton Contact',
        pressEvent: 'button-press',
        releaseEvent: 'button-release',
        supportsKeyBinding: true,
      },
    ],
  },

  'pushbutton-6mm': {
    title: '6mm Tactile Pushbutton',
    subtitle: 'Click on canvas, hold/latch here, or bind a key',
    clickOpensPanelDuringRun: false,
    controls: [
      {
        type: 'hold-button',
        key: 'press',
        label: 'Pushbutton Contact',
        pressEvent: 'button-press',
        releaseEvent: 'button-release',
        supportsKeyBinding: true,
      },
    ],
  },

  'slide-switch': {
    title: 'SPDT Slide Switch',
    subtitle: 'Selects between Pin 1 (GND) and Pin 3 (VCC)',
    clickOpensPanelDuringRun: false,
    controls: [
      {
        type: 'toggle',
        key: 'value',
        label: 'Switch Position',
        offLabel: 'Pin 1 (LOW)',
        onLabel: 'Pin 3 (HIGH)',
        defaultValue: 0,
        elementChangeEvent: true,
      },
    ],
  },

  'dip-switch-8': {
    title: '8-Channel DIP Switch',
    subtitle: 'Toggle individual grounded switch contacts',
    clickOpensPanelDuringRun: false,
    controls: [
      {
        type: 'dip8',
        key: 'values',
        label: 'Channels 1–8',
        defaultValues: [0, 0, 0, 0, 0, 0, 0, 0],
      },
    ],
  },

  'membrane-keypad': {
    title: '4×4 Membrane Keypad',
    subtitle: 'Click keys on canvas or press pad buttons below',
    clickOpensPanelDuringRun: false,
    controls: [
      {
        type: 'keypad',
        key: 'keypad',
        label: 'Matrix Keys',
        keys: ['1', '2', '3', 'A', '4', '5', '6', 'B', '7', '8', '9', 'C', '*', '0', '#', 'D'],
      },
    ],
  },

  'rotary-dialer': {
    title: 'Rotary Pulse Dialer',
    subtitle: 'Fires PSTN DIAL + PULSE trains (0 = 10 pulses)',
    clickOpensPanelDuringRun: false,
    controls: [
      {
        type: 'preset-grid',
        key: 'dial-digits',
        label: 'Dial Digit',
        columns: 5,
        presets: [1, 2, 3, 4, 5, 6, 7, 8, 9, 0].map(digit => ({
          label: String(digit),
          dialDigit: digit,
        })),
      },
    ],
  },
}

export function getComponentInputDef(type: string | null | undefined): ComponentInputDef | undefined {
  if (!type) return undefined
  return COMPONENT_INPUTS[type]
}

export function hasComponentInputs(type: string | null | undefined): boolean {
  return Boolean(type && COMPONENT_INPUTS[type])
}

function parsePropertyNumber(raw: unknown): number | undefined {
  if (typeof raw === 'number') return Number.isFinite(raw) ? raw : undefined
  if (typeof raw === 'string' && raw.trim() !== '') {
    const trimmed = raw.trim()
    const n = trimmed.toLowerCase().startsWith('0x') ? Number.parseInt(trimmed, 16) : Number(trimmed)
    return Number.isFinite(n) ? n : undefined
  }
  return undefined
}

/**
 * Compute initial control values from a component's stored project `properties`,
 * falling back to each control's canonical `defaultValue`.
 */
export function projectInputValues(
  type: string,
  properties: Record<string, unknown> | undefined,
): Record<string, unknown> {
  const def = getComponentInputDef(type)
  if (!def) return {}
  const props = properties ?? {}
  const out: Record<string, unknown> = {}
  for (const ctrl of def.controls) {
    if (ctrl.type === 'slider') {
      const propKey = ctrl.propertyKey ?? ctrl.key
      const parsed = parsePropertyNumber(props[propKey] ?? props[ctrl.key])
      out[ctrl.key] = parsed !== undefined ? Math.min(ctrl.max, Math.max(ctrl.min, parsed)) : ctrl.defaultValue
    } else if (ctrl.type === 'toggle') {
      const propKey = ctrl.propertyKey ?? ctrl.key
      const raw = props[propKey] ?? props[ctrl.key]
      if (typeof raw === 'boolean') out[ctrl.key] = raw ? 1 : 0
      else {
        const parsed = parsePropertyNumber(raw)
        out[ctrl.key] = parsed !== undefined ? (parsed >= 0.5 ? 1 : 0) : Number(Boolean(ctrl.defaultValue))
      }
    } else if (ctrl.type === 'dip8') {
      const raw = props.values
      if (Array.isArray(raw) && raw.length === 8) {
        out.values = raw.map(v => (Number(v) ? 1 : 0))
      } else {
        out.values = [...ctrl.defaultValues]
      }
    }
  }
  return out
}

/**
 * Convert live slider/toggle values back into canonical component `properties`
 * keys (respecting `propertyKey` and hex formatting where appropriate).
 */
export function toProjectPropertiesPatch(
  type: string,
  liveValues: Record<string, unknown>,
): Record<string, unknown> {
  const def = getComponentInputDef(type)
  if (!def) return {}
  const patch: Record<string, unknown> = {}
  for (const ctrl of def.controls) {
    if (ctrl.type === 'slider' && ctrl.key in liveValues) {
      const num = parsePropertyNumber(liveValues[ctrl.key])
      if (num === undefined) continue
      const targetKey = ctrl.propertyKey ?? ctrl.key
      patch[targetKey] = ctrl.format === 'hex8' ? formatControlNumber(num, 'hex8') : num
    } else if (ctrl.type === 'toggle' && ctrl.key in liveValues) {
      const targetKey = ctrl.propertyKey ?? ctrl.key
      patch[targetKey] = Number(liveValues[ctrl.key]) >= 0.5 ? 1 : 0
    } else if (ctrl.type === 'dip8' && Array.isArray(liveValues.values)) {
      patch.values = (liveValues.values as unknown[]).slice(0, 8).map(v => (Number(v) ? 1 : 0))
    }
  }
  return patch
}

// ── Keyboard button binding helpers ──────────────────────────────────────────

const MODIFIER_KEYS = new Set(['Shift', 'Control', 'Alt', 'Meta', 'CapsLock', 'NumLock', 'ScrollLock'])

export function isModifierKey(key: string): boolean {
  return MODIFIER_KEYS.has(key)
}

export function normalizeBoundKey(key: string): string {
  return key.length === 1 ? key.toLowerCase() : key
}

export function formatBoundKeyLabel(key: string): string {
  switch (key) {
    case ' ':
      return 'Space'
    case 'ArrowUp':
      return '↑'
    case 'ArrowDown':
      return '↓'
    case 'ArrowLeft':
      return '←'
    case 'ArrowRight':
      return '→'
    default:
      return key.length === 1 ? key.toUpperCase() : key
  }
}
