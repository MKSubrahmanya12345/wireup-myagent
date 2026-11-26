/**
 * <velxio-brushless-motor-a2212> — 2212-class outrunner brushless motor.
 *
 * Three phase leads (A, B, C) leave the stator on the left edge, matching the
 * way an ESC wires to them. The bell is drawn top-down so the rotating can is
 * what the user sees on the canvas; a real A2212 is a 28 mm can with a 3.17 mm
 * shaft, and the 2D footprint is kept close to that so the 3D bench can place
 * the same pins at true size.
 *
 * Pin layout (CSS pixels, 110 × 110):
 *   A (0, 45)   B (0, 55)   C (0, 65)
 */

interface ElementPin {
  name: string;
  x: number;
  y: number;
  number?: number;
  signals: unknown[];
}

const STYLE = ':host{display:inline-block;line-height:0}';

const SVG = `
<svg width="110" height="110" viewBox="0 0 110 110" xmlns="http://www.w3.org/2000/svg">
  <!-- Mounting cross -->
  <rect x="24" y="17" width="76" height="76" rx="6" fill="#3a4048" stroke="#22262c" stroke-width="2"/>
  <!-- Mounting holes -->
  <g fill="#15171b" stroke="#5a616b" stroke-width="1.5">
    <circle cx="30" cy="23" r="4"/>
    <circle cx="94" cy="23" r="4"/>
    <circle cx="30" cy="87" r="4"/>
    <circle cx="94" cy="87" r="4"/>
  </g>
  <!-- Stator base -->
  <circle cx="66" cy="55" r="36" fill="#2f353d" stroke="#1b1e23" stroke-width="2"/>
  <!-- Rotating bell -->
  <circle cx="66" cy="55" r="32" fill="#454c56" stroke="#1b1e23" stroke-width="1.5"/>
  <!-- Bell vent slots -->
  <g fill="#22272e">
    <rect x="64" y="28" width="4" height="12" rx="2"/>
    <rect x="64" y="70" width="4" height="12" rx="2"/>
    <rect x="39" y="53" width="12" height="4" rx="2"/>
    <rect x="81" y="53" width="12" height="4" rx="2"/>
    <rect x="47" y="36" width="4" height="10" rx="2" transform="rotate(-45 49 41)"/>
    <rect x="81" y="64" width="4" height="10" rx="2" transform="rotate(-45 83 69)"/>
    <rect x="47" y="64" width="4" height="10" rx="2" transform="rotate(45 49 69)"/>
    <rect x="81" y="36" width="4" height="10" rx="2" transform="rotate(45 83 41)"/>
  </g>
  <!-- Shaft -->
  <circle cx="66" cy="55" r="6" fill="#c6ccd4" stroke="#8a9099" stroke-width="1"/>
  <circle cx="66" cy="55" r="2.2" fill="#7d848d"/>
  <!-- Phase markings -->
  <text x="66" y="12" text-anchor="middle" font-family="sans-serif" font-size="7" font-weight="bold" fill="#c6ccd4">A2212</text>
  <text x="66" y="104" text-anchor="middle" font-family="sans-serif" font-size="6" fill="#8f97a1">1000KV</text>
  <!-- Phase leads -->
  <g stroke-width="3" fill="none" stroke-linecap="round">
    <path stroke="#1b1e23" d="M34 47 C 22 46 12 45 0 45"/>
    <path stroke="#b43a2e" d="M34 55 C 22 55 12 55 0 55"/>
    <path stroke="#d8a12a" d="M34 63 C 22 64 12 65 0 65"/>
  </g>
  <!-- Phase pads -->
  <g fill="#d8b45a">
    <rect x="0" y="42.5" width="5" height="5" rx="1"/>
    <rect x="0" y="52.5" width="5" height="5" rx="1"/>
    <rect x="0" y="62.5" width="5" height="5" rx="1"/>
  </g>
</svg>`;

export class BrushlessMotorA2212Element extends HTMLElement {
  static observedAttributes = ['kv', 'max_current', 'phase_resistance'];

  readonly pinInfo: ElementPin[] = [
    { name: 'A', x: 0, y: 45, number: 1, signals: [] },
    { name: 'B', x: 0, y: 55, number: 2, signals: [] },
    { name: 'C', x: 0, y: 65, number: 3, signals: [] },
  ];

  constructor() {
    super();
    this.attachShadow({ mode: 'open' }).innerHTML = `<style>${STYLE}</style>${SVG}`;
  }

  get kv(): number {
    return Number(this.getAttribute('kv') ?? 1000);
  }
  set kv(value: number) {
    this.setAttribute('kv', String(value));
  }

  get max_current(): number {
    return Number(this.getAttribute('max_current') ?? 15);
  }
  set max_current(value: number) {
    this.setAttribute('max_current', String(value));
  }

  get phase_resistance(): number {
    return Number(this.getAttribute('phase_resistance') ?? 0.09);
  }
  set phase_resistance(value: number) {
    this.setAttribute('phase_resistance', String(value));
  }
}

if (!customElements.get('velxio-brushless-motor-a2212')) {
  customElements.define('velxio-brushless-motor-a2212', BrushlessMotorA2212Element);
}
