/**
 * WireUp-tagged RC part visuals (wireup: true).
 *
 * These custom elements use the same realistic SVG-asset approach as the ESP32
 * board renderers. Pin coordinates below MUST match both the artwork and
 * backend/catalog/component-pins.json so wires attach to the visible pads.
 */

const STYLE = `
  :host { display: inline-block; line-height: 0; position: relative; }
  img { display: block; user-select: none; }
`;

type Pin = { name: string; x: number; y: number; number: number; signals: string[] };
type PartSpec = {
  tag: string;
  svgUrl: string;
  w: number;
  h: number;
  pins: Array<[string, number, number]>;
};

const SPECS: PartSpec[] = [
  {
    tag: 'velxio-nrf24l01-plus',
    svgUrl: '/parts/nrf24l01-plus.svg',
    w: 160,
    h: 104,
    pins: [
      ['VCC', 18, 28],
      ['GND', 18, 42],
      ['CE', 18, 56],
      ['CSN', 18, 70],
      ['IRQ', 142, 28],
      ['MISO', 142, 42],
      ['MOSI', 142, 56],
      ['SCK', 142, 70],
    ],
  },
  {
    tag: 'velxio-dc-motor',
    svgUrl: '/parts/dc-motor.svg',
    w: 150,
    h: 118,
    pins: [
      ['A', 18, 96],
      ['B', 132, 96],
    ],
  },
  {
    tag: 'velxio-battery-lipo-2s',
    svgUrl: '/parts/battery-lipo-2s.svg',
    w: 190,
    h: 110,
    pins: [
      ['+', 8, 55],
      ['−', 182, 55],
    ],
  },
  {
    tag: 'velxio-buck-5v',
    svgUrl: '/parts/reg-buck-5v.svg',
    w: 140,
    h: 100,
    pins: [
      ['VIN', 18, 30],
      ['GND', 18, 61],
      ['VOUT', 122, 47],
    ],
  },
  {
    tag: 'velxio-tb6612fng',
    svgUrl: '/parts/motor-driver-tb6612fng.svg',
    w: 170,
    h: 156,
    pins: [
      ['VM', 16, 26],
      ['GND', 16, 44],
      ['VCC', 16, 62],
      ['STBY', 16, 80],
      ['PWMA', 16, 98],
      ['AIN1', 16, 116],
      ['AIN2', 16, 134],
      ['AO1', 154, 26],
      ['AO2', 154, 44],
      ['BO1', 154, 62],
      ['BO2', 154, 80],
      ['BIN1', 154, 98],
      ['BIN2', 154, 116],
      ['PWMB', 154, 134],
    ],
  },
];

function makeElement(spec: PartSpec): void {
  if (customElements.get(spec.tag)) return;

  const pinInfo: Pin[] = spec.pins.map(([name, x, y], i) => ({
    name,
    x,
    y,
    number: i + 1,
    signals: [],
  }));

  class RcElement extends HTMLElement {
    readonly pinInfo = pinInfo;

    constructor() {
      super();
      this.attachShadow({ mode: 'open' }).innerHTML =
        `<style>${STYLE}</style>` +
        `<img src="${spec.svgUrl}" width="${spec.w}" height="${spec.h}" draggable="false" alt="${spec.tag}"/>`;
    }
  }

  customElements.define(spec.tag, RcElement);
}

SPECS.forEach(makeElement);

export {};
