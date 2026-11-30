"""First-party starter projects.

Everything else in the catalog is an export of the upstream Velxio examples
(``backend/templates/velxio-examples.json``). These two are ours: written for this
repository, wired to parts the browser runtime actually models, and kept free of
libraries outside the Arduino AVR core so a starter never asks the user to install
anything.

They live in the same shape as an upstream example on purpose. ``normalize_template``
then validates them exactly like anything else: the board, every part type, every pin
name and every wire is checked against the catalog, and the catalog is only published
after each template has been rebuilt into a real project through the canonical command
path (``SampleCatalog.validate``).

The sketches themselves are real Arduino firmware under
``backend/templates/first-party/``; they are compiled by the same compiler service as
any other project, and neither is pre-compiled here.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SOURCE_DIR = ROOT / 'backend/templates/first-party'

DINO_ID = 'uno-dino-oled'
SERVO_CLOCK_ID = 'uno-servo-clock'


def _sketch(filename):
    return (SOURCE_DIR / filename).read_text(encoding='utf-8')


EXAMPLES = [
    {
        'id': DINO_ID,
        'title': 'Arduino Uno: Dino Game on an OLED',
        'description': 'A one-button endless runner on a 128x64 SSD1306 OLED: the dino runs, '
                       'cacti scroll in, one press jumps. Score in the corner, GAME OVER waits '
                       'for a press to restart. Driven over raw I2C, no display library.',
        'category': 'games',
        'difficulty': 'intermediate',
        'languageMode': 'arduino',
        'boardType': 'arduino-uno',
        'boards': [{'boardKind': 'arduino-uno', 'x': 60, 'y': 60}],
        'files': [{'name': 'sketch.ino', 'content': _sketch('uno-dino-oled.ino')}],
        'components': [
            {'id': 'oled', 'type': 'velxio-ssd1306-i2c-4pin', 'x': 470, 'y': 70, 'properties': {}},
            {'id': 'button', 'type': 'wokwi-pushbutton', 'x': 380, 'y': 320, 'properties': {}},
        ],
        'wires': [
            {'id': 'w-oled-vcc', 'color': '#ff4444',
             'start': {'componentId': 'arduino-uno', 'pinName': '5V'},
             'end': {'componentId': 'oled', 'pinName': 'VCC'}},
            {'id': 'w-oled-gnd', 'color': '#000000',
             'start': {'componentId': 'arduino-uno', 'pinName': 'GND.2'},
             'end': {'componentId': 'oled', 'pinName': 'GND'}},
            {'id': 'w-oled-sda', 'color': '#22aaff',
             'start': {'componentId': 'arduino-uno', 'pinName': 'A4'},
             'end': {'componentId': 'oled', 'pinName': 'SDA'}},
            {'id': 'w-oled-scl', 'color': '#ff8800',
             'start': {'componentId': 'arduino-uno', 'pinName': 'A5'},
             'end': {'componentId': 'oled', 'pinName': 'SCL'}},
            {'id': 'w-button-pin', 'color': '#00aaff',
             'start': {'componentId': 'arduino-uno', 'pinName': '2'},
             'end': {'componentId': 'button', 'pinName': '1.l'}},
            {'id': 'w-button-gnd', 'color': '#000000',
             'start': {'componentId': 'arduino-uno', 'pinName': 'GND.1'},
             'end': {'componentId': 'button', 'pinName': '2.l'}},
        ],
        'libraries': [],
        'watch': 'Press the button on D2 to jump; the score sits in the top-right corner. '
                 'The frame is 1024 bytes over I2C at 400 kHz, one per 50 ms, so the game runs at '
                 '20 fps. On real hardware the button needs no resistor because the sketch uses '
                 'INPUT_PULLUP and the other leg is on GND.',
    },
    {
        'id': SERVO_CLOCK_ID,
        'title': 'Arduino Uno: Two-Servo Clock',
        'description': 'Two positional servos as clock hands: D9 sweeps the seconds (3 degrees per '
                       'second), D10 the minutes (3 degrees per minute). The pulse train is generated '
                       'in the sketch from millis(), so the hands cannot drift, and every second is '
                       'printed to the serial monitor.',
        'category': 'motors',
        'difficulty': 'intermediate',
        'languageMode': 'arduino',
        'boardType': 'arduino-uno',
        'boards': [{'boardKind': 'arduino-uno', 'x': 60, 'y': 60}],
        'files': [{'name': 'sketch.ino', 'content': _sketch('uno-servo-clock.ino')}],
        'components': [
            {'id': 'servo-seconds', 'type': 'wokwi-servo', 'x': 430, 'y': 80, 'properties': {}},
            {'id': 'servo-minutes', 'type': 'wokwi-servo', 'x': 610, 'y': 80, 'properties': {}},
        ],
        'wires': [
            {'id': 'w-sec-pwm', 'color': '#ff8800',
             'start': {'componentId': 'arduino-uno', 'pinName': '9'},
             'end': {'componentId': 'servo-seconds', 'pinName': 'PWM'}},
            {'id': 'w-sec-vcc', 'color': '#ff4444',
             'start': {'componentId': 'arduino-uno', 'pinName': '5V'},
             'end': {'componentId': 'servo-seconds', 'pinName': 'V+'}},
            {'id': 'w-sec-gnd', 'color': '#000000',
             'start': {'componentId': 'arduino-uno', 'pinName': 'GND.1'},
             'end': {'componentId': 'servo-seconds', 'pinName': 'GND'}},
            {'id': 'w-min-pwm', 'color': '#ffcc00',
             'start': {'componentId': 'arduino-uno', 'pinName': '10'},
             'end': {'componentId': 'servo-minutes', 'pinName': 'PWM'}},
            {'id': 'w-min-vcc', 'color': '#ff4444',
             'start': {'componentId': 'arduino-uno', 'pinName': '5V'},
             'end': {'componentId': 'servo-minutes', 'pinName': 'V+'}},
            {'id': 'w-min-gnd', 'color': '#000000',
             'start': {'componentId': 'arduino-uno', 'pinName': 'GND.2'},
             'end': {'componentId': 'servo-minutes', 'pinName': 'GND'}},
        ],
        'libraries': [],
        'watch': 'Open the serial monitor: one line per second as HH:MM:SS. Each servo gets a 544-2400 us '
                 'pulse every 20 ms (50 Hz), 3 degrees per step. Two servos at once draw more current '
                 'than the Uno 5 V pin should supply on a bench; power them from a separate 5 V supply '
                 'with a shared ground when you build it physically.',
    },
]

IDS = tuple(example['id'] for example in EXAMPLES)
