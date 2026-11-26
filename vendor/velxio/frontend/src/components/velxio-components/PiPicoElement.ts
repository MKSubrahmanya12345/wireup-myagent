/**
 * Raspberry Pi Pico (plain, non-W) Web Component
 *
 * Dimensions: 21 mm × 51 mm → 105 × 264 px (× 5 px/mm) — same dual 20-pin
 * header geometry as the Pico W, so the pin map is shared. Differences from
 * the W variant: GP25 drives the onboard LED (the runtime pokes `element.led`
 * from the RP2040 pin manager) and there is no CYW43 radio.
 */

const piPicoSvgUrl = '/boards/pi-pico.svg';

// Pi Pico pins: 1.6 mm → x=8 (left), 19.3 mm → x=97 (right)
const PINS_PI_PICO = [
  { name: 'GP0', x: 8, y: 17 },
  { name: 'GP1', x: 8, y: 30 },
  { name: 'GND.1', x: 8, y: 42 },
  { name: 'GP2', x: 8, y: 55 },
  { name: 'GP3', x: 8, y: 68 },
  { name: 'GP4', x: 8, y: 81 },
  { name: 'GP5', x: 8, y: 93 },
  { name: 'GND.2', x: 8, y: 106 },
  { name: 'GP6', x: 8, y: 119 },
  { name: 'GP7', x: 8, y: 131 },
  { name: 'GP8', x: 8, y: 144 },
  { name: 'GP9', x: 8, y: 157 },
  { name: 'GND.3', x: 8, y: 169 },
  { name: 'GP10', x: 8, y: 182 },
  { name: 'GP11', x: 8, y: 195 },
  { name: 'GP12', x: 8, y: 207 },
  { name: 'GP13', x: 8, y: 220 },
  { name: 'GND.4', x: 8, y: 233 },
  { name: 'GP14', x: 8, y: 246 },
  { name: 'GP15', x: 8, y: 258 },
  { name: 'GP16', x: 97, y: 258 },
  { name: 'GP17', x: 97, y: 246 },
  { name: 'GND.5', x: 97, y: 233 },
  { name: 'GP18', x: 97, y: 220 },
  { name: 'GP19', x: 97, y: 207 },
  { name: 'GP20', x: 97, y: 195 },
  { name: 'GP21', x: 97, y: 182 },
  { name: 'GND.6', x: 97, y: 169 },
  { name: 'GP22', x: 97, y: 157 },
  { name: 'RUN', x: 97, y: 144 },
  { name: 'GP26', x: 97, y: 131 },
  // Alias entries: examples and saved projects also reference the ADC pins
  // as A0/A1/A2 (Arduino-style) — same physical pins, same coordinates.
  { name: 'A0', x: 97, y: 131 },
  { name: 'GP27', x: 97, y: 119 },
  { name: 'A1', x: 97, y: 119 },
  { name: 'GND.7', x: 97, y: 106 },
  { name: 'GP28', x: 97, y: 93 },
  { name: 'A2', x: 97, y: 93 },
  { name: 'ADC_VREF', x: 97, y: 81 },
  { name: '3V3', x: 97, y: 68 },
  { name: '3V3_EN', x: 97, y: 55 },
  { name: 'GND.8', x: 97, y: 42 },
  { name: 'VSYS', x: 97, y: 30 },
  { name: 'VBUS', x: 97, y: 17 },
  // GP25 is the onboard LED, not a header pin — but pico-blink-style
  // examples wire an external LED to it for visibility. Anchor at the LED
  // silk so those wires stop falling back to the board corner.
  { name: 'GP25', x: 40, y: 14 },
];

class PiPicoElement extends HTMLElement {
  private _ledOn = false;
  private ledDot: HTMLElement | null = null;

  constructor() {
    super();
    this.attachShadow({ mode: 'open' });
  }

  connectedCallback() {
    this.render();
  }

  get pinInfo() {
    return PINS_PI_PICO;
  }

  /** Onboard LED (GP25) — driven by the RP2040 pin manager at runtime. */
  set led(on: boolean) {
    if (this._ledOn === on) return;
    this._ledOn = on;
    if (this.ledDot) {
      this.ledDot.style.background = on ? '#7CFF6B' : '#1c2a1e';
      this.ledDot.style.boxShadow = on ? '0 0 6px 2px rgba(124, 255, 107, 0.8)' : 'none';
    }
  }

  get led(): boolean {
    return this._ledOn;
  }

  private render() {
    if (!this.shadowRoot) return;
    this.shadowRoot.innerHTML = `
      <style>
        :host { display: inline-block; line-height: 0; position: relative; }
        .board-wrap { position: relative; line-height: 0; }
        img { display: block; }
        .led {
          position: absolute;
          left: 45px;
          top: 22px;
          width: 6px;
          height: 6px;
          border-radius: 50%;
          background: #1c2a1e;
          border: 1px solid rgba(0, 0, 0, 0.45);
          transition: background 80ms linear, box-shadow 80ms linear;
        }
      </style>
      <div class="board-wrap">
        <img
          src="${piPicoSvgUrl}"
          width="105"
          height="264"
          draggable="false"
          alt="Raspberry Pi Pico"
        />
        <span class="led" title="Onboard LED (GP25)"></span>
      </div>
    `;
    this.ledDot = this.shadowRoot.querySelector('.led');
    if (this._ledOn) this.led = true;
  }
}

if (typeof HTMLElement !== 'undefined' && !customElements.get('velxio-pi-pico')) {
  customElements.define('velxio-pi-pico', PiPicoElement);
}
