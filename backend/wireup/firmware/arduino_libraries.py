"""Arduino library management and missing-header auto-resolution for WireUp.

Adapted from Velxio (`vendor/velxio/backend/app/services/arduino_cli.py`,
`vendor/velxio/backend/app/api/routes/libraries.py`, and
`vendor/velxio/frontend/src/utils/libraryManifest.ts`) under GNU AGPLv3.

Supports both:
  1. Local `arduino-cli` execution (inside `wireup-compiler` or a self-hosted
     backend with `arduino-cli` installed), and
  2. Authenticated HTTPS proxying from `wireup-backend` to `REMOTE_COMPILE_URL`
     when compilation runs on the dedicated remote compiler container.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

# Matches GCC/avr-g++/xtensa-esp32-elf-g++ missing include diagnostics, e.g.:
#   sketch.ino:8:10: fatal error: Adafruit_GFX.h: No such file or directory
MISSING_HEADER_RE = re.compile(
    r"fatal error:\s*([A-Za-z0-9_./+-]+\.(?:h|hpp)):\s*No such file or directory",
    re.IGNORECASE,
)

# Sketch `#include <Foo.h>` or `#include "Foo.h"` directives (after comment stripping).
INCLUDE_DIRECTIVE_RE = re.compile(
    r'^\s*#\s*include\s*[<"]([^>"\n]+\.(?:h|hpp))[>"]',
    re.MULTILINE,
)

# Valid library spec characters: letters, digits, spaces, _, -, ., +, @, :
SAFE_LIB_SPEC_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.\-+@:/]{0,127}$")
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")

# Standard C/C++ and built-in AVR/ESP32/RP2040 core headers that are NEVER
# external Arduino Library Manager packages.
BUILTIN_HEADERS: frozenset[str] = frozenset({
    # C / C++ standard headers
    "assert.h", "ctype.h", "errno.h", "float.h", "inttypes.h", "limits.h",
    "locale.h", "math.h", "setjmp.h", "signal.h", "stdarg.h", "stdbool.h",
    "stddef.h", "stdint.h", "stdio.h", "stdlib.h", "string.h", "time.h",
    # AVR libc headers
    "avr/io.h", "avr/interrupt.h", "avr/pgmspace.h", "avr/eeprom.h",
    "avr/sleep.h", "avr/wdt.h", "util/delay.h", "util/atomic.h",
    # Arduino core & bundled core libraries
    "Arduino.h", "HardwareSerial.h", "Stream.h", "Print.h", "Printable.h",
    "WString.h", "WCharacter.h", "IPAddress.h", "Client.h", "Server.h",
    "Udp.h", "Wire.h", "SPI.h", "EEPROM.h", "SoftwareSerial.h", "HID.h",
    # ESP32 / RP2040 core-bundled headers
    "WiFi.h", "WiFiClient.h", "WiFiServer.h", "WiFiUdp.h", "WiFiClientSecure.h",
    "WebServer.h", "HTTPClient.h", "Preferences.h", "LittleFS.h", "SPIFFS.h",
    "FS.h", "SD.h", "Ticker.h", "Update.h", "BluetoothSerial.h",
})

# Unambiguous header -> official Arduino Library Manager package(s) mapping.
# Ordered primary-first, followed by any required companion libraries when a
# package's library.properties historically omitted a transitive dependency.
COMMON_HEADER_TO_LIBRARY: dict[str, list[str]] = {
    "Adafruit_GFX.h": ["Adafruit GFX Library", "Adafruit BusIO"],
    "Adafruit_SPITFT.h": ["Adafruit GFX Library", "Adafruit BusIO"],
    "Adafruit_GrayOLED.h": ["Adafruit GFX Library", "Adafruit BusIO"],
    "Adafruit_I2CDevice.h": ["Adafruit BusIO"],
    "Adafruit_SPIDevice.h": ["Adafruit BusIO"],
    "Adafruit_BusIO_Register.h": ["Adafruit BusIO"],
    "Adafruit_SSD1306.h": ["Adafruit SSD1306", "Adafruit GFX Library", "Adafruit BusIO"],
    "splash.h": ["Adafruit SSD1306"],
    "Adafruit_SH110X.h": ["Adafruit SH110X", "Adafruit GFX Library", "Adafruit BusIO"],
    "Adafruit_ILI9341.h": ["Adafruit ILI9341", "Adafruit GFX Library", "Adafruit BusIO"],
    "Adafruit_ST7735.h": ["Adafruit ST7735 and ST7789 Library", "Adafruit GFX Library", "Adafruit BusIO"],
    "Adafruit_ST7789.h": ["Adafruit ST7735 and ST7789 Library", "Adafruit GFX Library", "Adafruit BusIO"],
    "Adafruit_LEDBackpack.h": ["Adafruit LED Backpack Library", "Adafruit GFX Library", "Adafruit BusIO"],
    "Adafruit_PCD8544.h": ["Adafruit PCD8544 Nokia 5110 LCD library", "Adafruit GFX Library", "Adafruit BusIO"],
    "U8g2lib.h": ["U8g2"],
    "U8x8lib.h": ["U8g2"],
    "LiquidCrystal.h": ["LiquidCrystal"],
    "LiquidCrystal_I2C.h": ["LiquidCrystal I2C"],
    "hd44780.h": ["hd44780"],
    "TM1637Display.h": ["TM1637"],
    "LedControl.h": ["LedControl"],
    "MD_MAX72xx.h": ["MD_MAX72XX"],
    "MD_Parola.h": ["MD_Parola", "MD_MAX72XX"],
    "Servo.h": ["Servo"],
    "ESP32Servo.h": ["ESP32Servo"],
    "Stepper.h": ["Stepper"],
    "AccelStepper.h": ["AccelStepper"],
    "MultiStepper.h": ["AccelStepper"],
    "DHT.h": ["DHT sensor library", "Adafruit Unified Sensor"],
    "DHT_U.h": ["DHT sensor library", "Adafruit Unified Sensor"],
    "dhtnew.h": ["DHTNEW"],
    "DHTesp.h": ["DHT sensor library for ESPx"],
    "Adafruit_Sensor.h": ["Adafruit Unified Sensor"],
    "OneWire.h": ["OneWire"],
    "DallasTemperature.h": ["DallasTemperature", "OneWire"],
    "Adafruit_NeoPixel.h": ["Adafruit NeoPixel"],
    "FastLED.h": ["FastLED"],
    "Keypad.h": ["Keypad"],
    "RTClib.h": ["RTClib", "Adafruit BusIO"],
    "DS3231.h": ["DS3231"],
    "TimeLib.h": ["Time"],
    "IRremote.h": ["IRremote"],
    "IRremote.hpp": ["IRremote"],
    "NewPing.h": ["NewPing"],
    "Ultrasonic.h": ["Ultrasonic"],
    "HX711.h": ["HX711 Arduino Library"],
    "MFRC522.h": ["MFRC522"],
    "MPU6050.h": ["MPU6050"],
    "I2Cdev.h": ["MPU6050"],
    "Adafruit_MPU6050.h": ["Adafruit MPU6050", "Adafruit Unified Sensor", "Adafruit BusIO"],
    "Adafruit_BME280.h": ["Adafruit BME280 Library", "Adafruit Unified Sensor", "Adafruit BusIO"],
    "Adafruit_BMP280.h": ["Adafruit BMP280 Library", "Adafruit Unified Sensor", "Adafruit BusIO"],
    "Adafruit_BMP085.h": ["Adafruit BMP085 Library", "Adafruit BusIO"],
    "Adafruit_AHTX0.h": ["Adafruit AHTX0", "Adafruit Unified Sensor", "Adafruit BusIO"],
    "Adafruit_SHT31.h": ["Adafruit SHT31 Library", "Adafruit BusIO"],
    "Adafruit_INA219.h": ["Adafruit INA219", "Adafruit BusIO"],
    "Adafruit_ADS1X15.h": ["Adafruit ADS1X15", "Adafruit BusIO"],
    "Adafruit_MCP23X17.h": ["Adafruit MCP23017 Arduino Library", "Adafruit BusIO"],
    "Adafruit_PWMServoDriver.h": ["Adafruit PWM Servo Driver Library", "Adafruit BusIO"],
    "Adafruit_VL53L0X.h": ["Adafruit_VL53L0X", "Adafruit BusIO"],
    "VL53L0X.h": ["VL53L0X"],
    "BH1750.h": ["BH1750"],
    "MAX6675.h": ["MAX6675 library"],
    "MAX30105.h": ["SparkFun MAX3010x Pulse and Proximity Sensor Library"],
    "ArduinoJson.h": ["ArduinoJson"],
    "ArduinoJson.hpp": ["ArduinoJson"],
    "PubSubClient.h": ["PubSubClient"],
    "TinyGPS++.h": ["TinyGPSPlus"],
    "TinyGPSPlus.h": ["TinyGPSPlus"],
    "Bounce2.h": ["Bounce2"],
    "Encoder.h": ["Encoder"],
    "PID_v1.h": ["PID"],
    "LoRa.h": ["LoRa"],
    "RF24.h": ["RF24"],
    "mcp_can.h": ["MCP_CAN_lib"],
}

# Curated fallback catalog used when neither local `arduino-cli` nor a live
# remote `/libraries/search` endpoint is reachable (e.g., offline dev/tests).
CURATED_ARDUINO_LIBRARIES: list[dict[str, Any]] = [
    {
        "name": "Adafruit GFX Library",
        "author": "Adafruit",
        "sentence": "Core graphics library for OLED, TFT, and LED matrix displays (provides Adafruit_GFX.h).",
        "category": "Display",
        "provides_includes": ["Adafruit_GFX.h", "Adafruit_SPITFT.h", "Adafruit_GrayOLED.h"],
        "latest": {"version": "1.11.11", "author": "Adafruit", "sentence": "Core graphics library for displays."},
    },
    {
        "name": "Adafruit SSD1306",
        "author": "Adafruit",
        "sentence": "SSD1306 128x64 and 128x32 I2C/SPI monochrome OLED driver (provides Adafruit_SSD1306.h).",
        "category": "Display",
        "provides_includes": ["Adafruit_SSD1306.h", "splash.h"],
        "latest": {"version": "2.5.13", "author": "Adafruit", "sentence": "SSD1306 OLED driver."},
    },
    {
        "name": "Adafruit BusIO",
        "author": "Adafruit",
        "sentence": "I2C, SPI, and generic register abstraction helper library required by Adafruit drivers.",
        "category": "Communication",
        "provides_includes": ["Adafruit_I2CDevice.h", "Adafruit_SPIDevice.h", "Adafruit_BusIO_Register.h"],
        "latest": {"version": "1.17.0", "author": "Adafruit", "sentence": "I2C and SPI helper library."},
    },
    {
        "name": "Adafruit SH110X",
        "author": "Adafruit",
        "sentence": "SH1106 / SH1107 128x64 & 128x128 OLED display driver.",
        "category": "Display",
        "provides_includes": ["Adafruit_SH110X.h"],
        "latest": {"version": "2.1.11", "author": "Adafruit", "sentence": "SH110X OLED driver."},
    },
    {
        "name": "Adafruit ILI9341",
        "author": "Adafruit",
        "sentence": "Library for Adafruit ILI9341 2.4/2.8/3.2 inch color SPI TFT displays.",
        "category": "Display",
        "provides_includes": ["Adafruit_ILI9341.h"],
        "latest": {"version": "1.6.1", "author": "Adafruit", "sentence": "ILI9341 TFT display library."},
    },
    {
        "name": "U8g2",
        "author": "oliver",
        "sentence": "Monochrome LCD, OLED and eInk library (SSD1306, SH1106, ST7920, PCD8544).",
        "category": "Display",
        "provides_includes": ["U8g2lib.h", "U8x8lib.h"],
        "latest": {"version": "2.35.30", "author": "oliver", "sentence": "Monochrome display library."},
    },
    {
        "name": "LiquidCrystal",
        "author": "Arduino, Adafruit",
        "sentence": "Parallel HD44780 character LCD driver (16x2, 20x4).",
        "category": "Display",
        "provides_includes": ["LiquidCrystal.h"],
        "latest": {"version": "1.0.7", "author": "Arduino", "sentence": "HD44780 parallel LCD library."},
    },
    {
        "name": "LiquidCrystal I2C",
        "author": "Frank de Brabander",
        "sentence": "PCF8574 I2C backpack character LCD library (16x2, 20x4).",
        "category": "Display",
        "provides_includes": ["LiquidCrystal_I2C.h"],
        "latest": {"version": "1.1.2", "author": "Frank de Brabander", "sentence": "I2C character LCD library."},
    },
    {
        "name": "DHT sensor library",
        "author": "Adafruit",
        "sentence": "Arduino library for DHT11, DHT22, and AM2302 temperature & humidity sensors.",
        "category": "Sensors",
        "provides_includes": ["DHT.h", "DHT_U.h"],
        "latest": {"version": "1.4.6", "author": "Adafruit", "sentence": "DHT11/DHT22 temperature & humidity sensor library."},
    },
    {
        "name": "Adafruit Unified Sensor",
        "author": "Adafruit",
        "sentence": "Required common sensor abstraction layer (Adafruit_Sensor.h).",
        "category": "Sensors",
        "provides_includes": ["Adafruit_Sensor.h"],
        "latest": {"version": "1.1.15", "author": "Adafruit", "sentence": "Unified sensor driver base."},
    },
    {
        "name": "Adafruit NeoPixel",
        "author": "Adafruit",
        "sentence": "Driver for WS2812 / WS2812B / SK6812 addressable RGB LEDs and rings.",
        "category": "Display",
        "provides_includes": ["Adafruit_NeoPixel.h"],
        "latest": {"version": "1.12.4", "author": "Adafruit", "sentence": "WS2812 NeoPixel LED driver."},
    },
    {
        "name": "FastLED",
        "author": "Daniel Garcia",
        "sentence": "High-performance addressable LED animation library (WS2812B, APA102, NeoPixel).",
        "category": "Display",
        "provides_includes": ["FastLED.h"],
        "latest": {"version": "3.9.13", "author": "Daniel Garcia", "sentence": "Addressable LED library."},
    },
    {
        "name": "Servo",
        "author": "Michael Margolis, Arduino",
        "sentence": "Standard RC hobby servo control library (Servo.h).",
        "category": "Device Control",
        "provides_includes": ["Servo.h"],
        "latest": {"version": "1.2.2", "author": "Arduino", "sentence": "RC servo motor control."},
    },
    {
        "name": "AccelStepper",
        "author": "Mike McCauley",
        "sentence": "Acceleration/deceleration stepper motor driver (A4988, DRV8825, ULN2003).",
        "category": "Device Control",
        "provides_includes": ["AccelStepper.h", "MultiStepper.h"],
        "latest": {"version": "1.64.0", "author": "Mike McCauley", "sentence": "Stepper motor driver with acceleration."},
    },
    {
        "name": "Keypad",
        "author": "Mark Stanley, Alexander Brevig",
        "sentence": "Matrix keypad scanning library (3x4, 4x4 membrane keypads).",
        "category": "Device Control",
        "provides_includes": ["Keypad.h"],
        "latest": {"version": "3.1.1", "author": "Mark Stanley, Alexander Brevig", "sentence": "Matrix keypad scanner."},
    },
    {
        "name": "OneWire",
        "author": "Paul Stoffregen",
        "sentence": "1-Wire bus protocol library for DS18B20 and Maxim/Dallas devices.",
        "category": "Communication",
        "provides_includes": ["OneWire.h"],
        "latest": {"version": "2.3.8", "author": "Paul Stoffregen", "sentence": "1-Wire communication library."},
    },
    {
        "name": "DallasTemperature",
        "author": "Miles Burton",
        "sentence": "DS18B20 1-Wire digital temperature sensor library.",
        "category": "Sensors",
        "provides_includes": ["DallasTemperature.h"],
        "latest": {"version": "3.11.0", "author": "Miles Burton", "sentence": "DS18B20 temperature sensor library."},
    },
    {
        "name": "RTClib",
        "author": "Adafruit",
        "sentence": "Real-time clock library for DS1307, DS3231, and PCF8523 I2C RTC modules.",
        "category": "Timing",
        "provides_includes": ["RTClib.h"],
        "latest": {"version": "2.1.4", "author": "Adafruit", "sentence": "DS1307 / DS3231 RTC library."},
    },
    {
        "name": "IRremote",
        "author": "shirriff, z3t0, ArminJo",
        "sentence": "Send and receive infrared remote signals (NEC, Sony, RC5, RC6).",
        "category": "Communication",
        "provides_includes": ["IRremote.hpp", "IRremote.h"],
        "latest": {"version": "4.4.1", "author": "ArminJo", "sentence": "Infrared remote library."},
    },
    {
        "name": "TM1637",
        "author": "Avishay Orpaz",
        "sentence": "4-digit 7-segment TM1637 display driver (TM1637Display.h).",
        "category": "Display",
        "provides_includes": ["TM1637Display.h"],
        "latest": {"version": "1.2.0", "author": "Avishay Orpaz", "sentence": "TM1637 7-segment display library."},
    },
    {
        "name": "NewPing",
        "author": "Tim Eckel",
        "sentence": "HC-SR04 ultrasonic distance sensor library with non-blocking ping support.",
        "category": "Sensors",
        "provides_includes": ["NewPing.h"],
        "latest": {"version": "1.9.7", "author": "Tim Eckel", "sentence": "Ultrasonic sensor library."},
    },
    {
        "name": "MPU6050",
        "author": "Electronic Cats",
        "sentence": "MPU6050 6-axis accelerometer and gyroscope I2C driver.",
        "category": "Sensors",
        "provides_includes": ["MPU6050.h", "I2Cdev.h"],
        "latest": {"version": "1.4.3", "author": "Electronic Cats", "sentence": "MPU6050 IMU sensor library."},
    },
    {
        "name": "HX711 Arduino Library",
        "author": "Bogdan Necula",
        "sentence": "24-bit load cell amplifier library for weight scales (HX711.h).",
        "category": "Sensors",
        "provides_includes": ["HX711.h"],
        "latest": {"version": "0.7.5", "author": "Bogdan Necula", "sentence": "HX711 load cell library."},
    },
    {
        "name": "MFRC522",
        "author": "GithubCommunity",
        "sentence": "13.56 MHz SPI RFID reader/writer library (MFRC522.h).",
        "category": "Communication",
        "provides_includes": ["MFRC522.h"],
        "latest": {"version": "1.4.11", "author": "GithubCommunity", "sentence": "MFRC522 RFID library."},
    },
    {
        "name": "ArduinoJson",
        "author": "Benoit Blanchon",
        "sentence": "Efficient JSON serialization and deserialization library for embedded C++.",
        "category": "Data Processing",
        "provides_includes": ["ArduinoJson.h", "ArduinoJson.hpp"],
        "latest": {"version": "7.3.0", "author": "Benoit Blanchon", "sentence": "Embedded JSON library."},
    },
    {
        "name": "MD_MAX72XX",
        "author": "MajicDesigns",
        "sentence": "MAX7219 / MAX7221 8x8 LED matrix display hardware library.",
        "category": "Display",
        "provides_includes": ["MD_MAX72xx.h"],
        "latest": {"version": "3.5.1", "author": "MajicDesigns", "sentence": "MAX7219 LED matrix library."},
    },
    {
        "name": "LedControl",
        "author": "Eberhard Fahle",
        "sentence": "MAX7219 and MAX7221 7-segment and 8x8 LED matrix driver.",
        "category": "Display",
        "provides_includes": ["LedControl.h"],
        "latest": {"version": "1.0.6", "author": "Eberhard Fahle", "sentence": "MAX7219 LED driver."},
    },
]

_LOWER_HEADER_MAP: dict[str, list[str]] = {
    header.lower(): libs for header, libs in COMMON_HEADER_TO_LIBRARY.items()
}

_INDEX_DOWNLOAD_MARKERS = (
    "error downloading index",
    "library_index.tar.bz2",
    "library_index.json",
    "package_index.json",
    "error updating library index",
    "error initializing instance",
    "index file doesn't exist",
    "library_index.json: no such file",
)
_NETWORK_MARKERS = (
    "downloads.arduino.cc",
    "dial tcp",
    "dial udp",
    "network is unreachable",
    "no such host",
    "connection refused",
    "tls handshake",
    "i/o timeout",
    "context deadline exceeded",
    "proxy",
)


def normalize_lib_name(name: str) -> str:
    """Alphanumeric lowercase normalization matching Velxio's `normalizeLibName`."""
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def bare_lib_name(spec: str) -> str:
    """Strip `@version` or `@wokwi:hash` suffix from a library spec."""
    text = (spec or "").strip()
    if "@wokwi:" in text:
        return text.split("@wokwi:", 1)[0].strip()
    at = text.rfind("@")
    return text[:at].strip() if at > 0 else text


def validate_lib_spec(spec: str) -> str:
    """Validate and sanitize a library name or `Name@version` spec."""
    cleaned = (spec or "").strip()
    if not cleaned or len(cleaned) > 128:
        raise ValueError("Library name must be 1 to 128 characters.")
    if cleaned.startswith("-") or "\x00" in cleaned or "\n" in cleaned or "\r" in cleaned:
        raise ValueError("Invalid library specification.")
    if not SAFE_LIB_SPEC_RE.fullmatch(cleaned):
        raise ValueError("Library specification contains unsupported characters.")
    if cleaned.endswith("@latest"):
        cleaned = cleaned[:-7].strip()
    return cleaned


def normalize_manifest_list(libraries: list[str] | None) -> list[str]:
    """Validate, deduplicate, and canonicalize a project's `libraries` manifest."""
    if not libraries:
        return []
    if not isinstance(libraries, list) or len(libraries) > 64:
        raise ValueError("Project libraries must be a list of at most 64 library specs.")
    seen: set[str] = set()
    output: list[str] = []
    for raw in libraries:
        if not isinstance(raw, str) or not raw.strip():
            continue
        spec = validate_lib_spec(raw)
        key = normalize_lib_name(bare_lib_name(spec))
        if not key or key in seen:
            continue
        seen.add(key)
        output.append(spec)
    return output


def merge_library_manifests(current: list[str] | None, additions: list[str] | None) -> list[str]:
    """Fold newly installed / auto-resolved libraries into a project's manifest."""
    base = list(current or [])
    have = {normalize_lib_name(bare_lib_name(item)) for item in base if isinstance(item, str)}
    for item in additions or []:
        if not isinstance(item, str) or not item.strip():
            continue
        try:
            spec = validate_lib_spec(item)
        except ValueError:
            continue
        bare = bare_lib_name(spec)
        norm = normalize_lib_name(bare)
        if norm and norm not in have:
            have.add(norm)
            base.append(bare)
    return base


def strip_c_comments(source: str) -> str:
    """Blank out `//` and `/* ... */` comments so commented `#include`s are ignored."""
    out: list[str] = []
    i = 0
    n = len(source)
    in_string: str | None = None
    while i < n:
        ch = source[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(source[i + 1])
                i += 2
                continue
            if ch == in_string:
                in_string = None
            i += 1
            continue
        if ch in ('"', "'"):
            in_string = ch
            out.append(ch)
            i += 1
            continue
        two = source[i : i + 2]
        if two == "//":
            j = source.find("\n", i)
            i = n if j < 0 else j
        elif two == "/*":
            j = source.find("*/", i + 2)
            i = n if j < 0 else j + 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def extract_sketch_includes(source: str) -> list[str]:
    """Return non-builtin `#include` header names referenced in live sketch code."""
    clean = strip_c_comments(source or "")
    headers: list[str] = []
    seen: set[str] = set()
    builtin_lower = {h.lower() for h in BUILTIN_HEADERS}
    for match in INCLUDE_DIRECTIVE_RE.finditer(clean):
        header = match.group(1).strip()
        base = Path(header).name
        if header.lower() in builtin_lower or base.lower() in builtin_lower:
            continue
        if header not in seen:
            seen.add(header)
            headers.append(header)
    return headers


def extract_missing_headers(stderr: str | None) -> list[str]:
    """Extract missing `.h`/`.hpp` filenames from compiler `fatal error:` output."""
    if not stderr:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for match in MISSING_HEADER_RE.finditer(stderr):
        header = match.group(1).strip()
        if header and header not in seen:
            seen.add(header)
            found.append(header)
    return found


def humanize_cli_error(raw: str | None, *, action: str = "run arduino-cli") -> str:
    """Turn raw `arduino-cli` text/JSON failures into a clear, actionable message."""
    text = (raw or "").strip()
    if text.startswith("{"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                parts = [str(obj.get("error") or "")]
                warns = obj.get("warnings")
                if isinstance(warns, list):
                    parts.extend(str(w) for w in warns)
                text = "\n".join(p for p in parts if p).strip()
        except ValueError:
            pass
    low = text.lower()
    if any(m in low for m in _INDEX_DOWNLOAD_MARKERS) or (
        "index" in low and any(m in low for m in _NETWORK_MARKERS)
    ):
        return (
            f"Could not {action}: the Arduino library index is unavailable and "
            "arduino-cli could not download it from downloads.arduino.cc."
        )
    if "can't download library" in low or (
        "download" in low and any(m in low for m in _NETWORK_MARKERS)
    ):
        return f"Could not {action}: downloading the library archive from downloads.arduino.cc failed."
    if not text:
        return f"Could not {action}: arduino-cli returned no output."
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), text)
    return f"Could not {action}: {first[:300]}"


def _enrich_latest_release(libraries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Populate `lib['latest']` from `lib['releases']` matching Velxio's schema."""
    def _parse_version(version_str: str) -> tuple[int, ...]:
        parts = version_str.split(".")
        if any(not p.isdigit() for p in parts):
            return (0,)
        return tuple(int(p) for p in parts)

    for lib in libraries:
        if not isinstance(lib, dict):
            continue
        releases = lib.get("releases")
        if isinstance(releases, dict) and releases and "latest" not in lib:
            latest_key = max(releases.keys(), key=_parse_version)
            release_meta = releases.get(latest_key) or {}
            if isinstance(release_meta, dict):
                lib["latest"] = {**release_meta, "version": latest_key}
        latest = lib.get("latest")
        if isinstance(latest, dict):
            lib.setdefault("version", latest.get("version"))
            lib.setdefault("author", latest.get("author"))
            lib.setdefault("sentence", latest.get("sentence"))
            if "provides_includes" in latest and "provides_includes" not in lib:
                lib["provides_includes"] = latest["provides_includes"]
    return libraries


def search_curated_libraries(query: str) -> list[dict[str, Any]]:
    """Search the built-in curated library list when `arduino-cli` is offline/absent."""
    q = (query or "").strip().lower()
    if not q:
        return list(CURATED_ARDUINO_LIBRARIES)
    q_norm = normalize_lib_name(q.removesuffix(".h").removesuffix(".hpp"))
    scored: list[tuple[int, dict[str, Any]]] = []
    for entry in CURATED_ARDUINO_LIBRARIES:
        name = entry["name"]
        includes = [inc.lower() for inc in entry.get("provides_includes", [])]
        haystack = f"{name} {entry.get('author', '')} {entry.get('sentence', '')} {' '.join(includes)}".lower()
        score = 0
        if q in includes or f"{q}.h" in includes:
            score += 100
        if normalize_lib_name(name) == q_norm:
            score += 90
        elif q_norm and q_norm in normalize_lib_name(name):
            score += 60
        elif q in haystack:
            score += 30
        if score > 0:
            scored.append((score, dict(entry)))
    scored.sort(key=lambda item: (-item[0], item[1]["name"]))
    return [item[1] for item in scored]


def rank_search_candidates_for_header(header: str, candidates: list[dict[str, Any]]) -> list[str]:
    """Rank `arduino-cli lib search` results for a missing `.h`/`.hpp` header."""
    base = Path(header).name
    base_lower = base.lower()
    stem = re.sub(r"\.(?:h|hpp)$", "", base, flags=re.IGNORECASE)
    stem_norm = normalize_lib_name(stem)

    scored: list[tuple[int, str]] = []
    for lib in candidates:
        if not isinstance(lib, dict):
            continue
        name = str(lib.get("name") or "").strip()
        if not name:
            continue
        latest = lib.get("latest") if isinstance(lib.get("latest"), dict) else {}
        provides = lib.get("provides_includes") or latest.get("provides_includes") or []
        provides_lower = {str(inc).lower() for inc in provides if isinstance(inc, str)}
        name_norm = normalize_lib_name(name)

        score = 0
        if base_lower in provides_lower or header.lower() in provides_lower:
            score += 200
        if name_norm == stem_norm:
            score += 120
        elif name_norm == f"{stem_norm}library" or name_norm == f"arduino{stem_norm}":
            score += 105
        elif stem_norm and stem_norm in name_norm:
            score += 55

        # Prefer canonical upstream maintainers over forks when headers tie.
        author = str(lib.get("author") or latest.get("author") or "").lower()
        if any(vendor in author or name.lower().startswith(vendor) for vendor in ("adafruit", "arduino", "sparkfun", "pololu", "paul stoffregen")):
            score += 25
        if any(tag in name.lower() for tag in ("fork", "deprecated", "clone", "esp8266 only")):
            score -= 40

        if score >= 55:
            scored.append((score, name))

    scored.sort(key=lambda item: (-item[0], len(item[1]), item[1]))
    seen: set[str] = set()
    ordered: list[str] = []
    for _score, name in scored:
        norm = normalize_lib_name(name)
        if norm not in seen:
            seen.add(norm)
            ordered.append(name)
    return ordered


def resolve_known_header(header: str) -> list[str]:
    """Fast deterministic lookup from `COMMON_HEADER_TO_LIBRARY`."""
    direct = _LOWER_HEADER_MAP.get(header.lower())
    if direct:
        return list(direct)
    base = Path(header).name.lower()
    if base in _LOWER_HEADER_MAP:
        return list(_LOWER_HEADER_MAP[base])
    return []


def _clean_cli_env() -> dict[str, str]:
    """Pass only safe system, Go GC bounds, and `ARDUINO_*` variables to `arduino-cli` subprocesses."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key in ("PATH", "HOME", "TMPDIR", "TMP", "TEMP", "LANG", "LC_ALL", "USERPROFILE", "SYSTEMROOT", "GOGC", "GOMEMLIMIT")
        or key.startswith("ARDUINO_")
    }
    env.setdefault("GOGC", "40")
    env.setdefault("GOMEMLIMIT", "300MiB")
    return env


def _scan_disk_installed_library_norms() -> set[str]:
    """Fast pure-Python scan of `library.properties` on disk to avoid spawning `arduino-cli lib list`."""
    norms: set[str] = set()
    roots: list[Path] = []
    user_dir = os.getenv("ARDUINO_DIRECTORIES_USER")
    if user_dir:
        roots.append(Path(user_dir) / "libraries")
    home_dir = os.getenv("HOME")
    if home_dir:
        roots.append(Path(home_dir) / "Arduino" / "libraries")
    data_dir = os.getenv("ARDUINO_DIRECTORIES_DATA")
    if data_dir:
        pkgs = Path(data_dir) / "packages"
        if pkgs.is_dir():
            roots.extend(pkgs.glob("*/*/*/libraries"))

    for lib_root in roots:
        if not lib_root.is_dir():
            continue
        for props in lib_root.glob("*/library.properties"):
            try:
                for line in props.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.startswith("name="):
                        lib_name = line.split("=", 1)[1].strip()
                        if lib_name:
                            norms.add(normalize_lib_name(lib_name))
                        break
            except OSError:
                continue
    return norms


def find_arduino_cli(explicit: str | None = None) -> str | None:
    """Locate an executable `arduino-cli` binary if installed locally."""
    candidates = [
        explicit,
        os.getenv("ARDUINO_CLI_PATH"),
        shutil.which("arduino-cli"),
        "/usr/local/bin/arduino-cli",
        "/opt/render/project/src/bin/arduino-cli",
        str(Path(__file__).resolve().parents[3] / "bin" / "arduino-cli"),
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


class ArduinoLibraryManager:
    """Velxio-compatible Arduino library manager supporting local CLI and remote compiler proxy."""

    def __init__(self, cli_path: str | None = None, lock: asyncio.Lock | None = None):
        self._explicit_cli = cli_path
        self._lock = lock or asyncio.Lock()
        self._index_updated = False

    @property
    def cli_path(self) -> str | None:
        return find_arduino_cli(self._explicit_cli)

    def _remote_config(self) -> tuple[str, str] | None:
        url = os.getenv("REMOTE_COMPILE_URL", "").strip().strip('\'"').strip()
        if not url:
            return None
        token = os.getenv("REMOTE_COMPILE_TOKEN", "").strip().strip('\'"').strip()
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or not (32 <= len(token) <= 256):
            return None
        return url.rstrip("/"), token

    async def _remote_request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout_s: float = 90.0,
    ) -> tuple[int, dict[str, Any] | None]:
        cfg = self._remote_config()
        if cfg is None:
            return 0, None
        base_url, token = cfg
        import httpx

        raw_delays = os.getenv("WIREUP_REMOTE_WAKE_DELAYS", "").strip()
        if raw_delays:
            delays = tuple(float(p.strip()) for p in raw_delays.split(",") if p.strip())
        else:
            delays = (2.0, 3.0, 4.0, 5.0, 5.0, 5.0)

        last_exc: Exception | None = None
        for attempt in range(len(delays) + 1):
            try:
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(timeout_s, connect=15.0),
                    follow_redirects=False,
                    trust_env=False,
                ) as client:
                    response = await client.request(
                        method,
                        f"{base_url}{path}",
                        params=params,
                        json=json_body,
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    if response.status_code in (502, 503, 504) and attempt < len(delays):
                        await asyncio.sleep(delays[attempt])
                        continue
                    try:
                        payload = response.json()
                    except ValueError:
                        payload = None
                    return response.status_code, payload if isinstance(payload, dict) else None
            except Exception as exc:
                last_exc = exc
                if isinstance(exc, httpx.HTTPError) and attempt < len(delays):
                    await asyncio.sleep(delays[attempt])
                    continue
                return 503, {"success": False, "error": f"Remote compiler unreachable: {exc}"}
        return 503, {"success": False, "error": f"Remote compiler unreachable: {last_exc}"}

    async def _run_cli(self, args: list[str], *, timeout_s: float = 90.0) -> tuple[int, str, str]:
        cli = self.cli_path
        if not cli:
            return 127, "", "arduino-cli is not installed on this service."

        def _exec() -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [cli, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=_clean_cli_env(),
                timeout=timeout_s,
            )

        try:
            proc = await asyncio.to_thread(_exec)
        except subprocess.TimeoutExpired as exc:
            # A cold `lib search` on a machine with no cached index can spend
            # its whole budget downloading library_index.json. Surface that as
            # an ordinary failure (124) instead of letting the exception escape
            # past the curated-catalog fallback.
            def _text(value: object) -> str:
                if isinstance(value, bytes):
                    return value.decode("utf-8", "replace")
                return value or ""

            stderr = _text(exc.stderr)
            hint = (
                f"arduino-cli {' '.join(args[:2])} timed out after "
                f"{float(timeout_s):.1f}s (the Arduino library index may need "
                "downloading; using the built-in catalog)"
            )
            return 124, _text(exc.stdout), (stderr + "\n" + hint).strip()
        return proc.returncode, proc.stdout or "", proc.stderr or ""

    def _index_path(self) -> Path | None:
        data_dir = os.getenv("ARDUINO_DIRECTORIES_DATA")
        if data_dir:
            return Path(data_dir) / "library_index.json"
        home = os.getenv("HOME") or os.getenv("USERPROFILE")
        return Path(home) / ".arduino15" / "library_index.json" if home else None

    def _index_fresh(self, max_age_s: float = 7 * 24 * 3600) -> bool:
        """Cheap file check: skip a 61 MB re-download when the index is current."""
        path = self._index_path()
        try:
            if path is None or not path.is_file() or path.stat().st_size < 1024:
                return False
            return (time.time() - path.stat().st_mtime) < max_age_s
        except OSError:
            return False

    async def ensure_index(self, *, force: bool = False) -> bool:
        """Ensure `library_index.json` exists locally so `search` and `install` succeed."""
        if self._index_updated and not force:
            return True
        if not force and self._index_fresh():
            self._index_updated = True
            return True
        code, _out, _err = await self._run_cli(["lib", "update-index"], timeout_s=90.0)
        if code == 0:
            self._index_updated = True
            return True
        return False

    async def search_libraries(self, query: str) -> dict[str, Any]:
        """Search the Arduino Library Index (remote compiler -> local CLI -> curated fallback)."""
        cleaned = (query or "").strip()
        if not cleaned or len(cleaned) > 120:
            return {"success": False, "libraries": [], "error": "Search query must be 1 to 120 characters."}

        # If header name was passed (e.g. "Adafruit_GFX.h"), prefer searching the stem too.
        remote = self._remote_config()
        if remote is not None and not self.cli_path:
            status, payload = await self._remote_request("GET", "/libraries/search", params={"q": cleaned})
            if status == 200 and payload and payload.get("success"):
                return {
                    "success": True,
                    "libraries": payload.get("libraries", []),
                    "source": "remote-compiler",
                }
            # Fallback to curated catalog if remote compiler hasn't redeployed `/libraries/*` yet
            curated = search_curated_libraries(cleaned)
            return {
                "success": True,
                "libraries": curated,
                "source": "curated-fallback",
            }

        if not self.cli_path:
            return {
                "success": True,
                "libraries": search_curated_libraries(cleaned),
                "source": "curated-fallback",
            }

        # Serialize reads of the 61 MB index: parallel searches on a small box
        # otherwise stack up past the timeout and all fail together.
        async with self._lock:
            await self.ensure_index()
            code, stdout, stderr = await self._run_cli(
                ["lib", "search", cleaned, "--format", "json"], timeout_s=60.0
            )
            if code != 0 and any(m in (stderr + stdout).lower() for m in _INDEX_DOWNLOAD_MARKERS):
                await self.ensure_index(force=True)
                code, stdout, stderr = await self._run_cli(
                    ["lib", "search", cleaned, "--format", "json"], timeout_s=60.0
                )

        if code != 0:
            # Network/timeout/index failures fall back to the curated catalog
            # instead of surfacing a tool exception to the user.
            curated = search_curated_libraries(cleaned)
            if curated:
                return {"success": True, "libraries": curated, "source": "curated-fallback"}
            return {
                "success": False,
                "libraries": [],
                "error": humanize_cli_error(stderr or stdout, action=f"search libraries for '{cleaned}'"),
            }

        try:
            parsed = json.loads(stdout) if stdout.strip() else {}
            libs = parsed.get("libraries") or []
            return {"success": True, "libraries": _enrich_latest_release(libs), "source": "arduino-cli"}
        except json.JSONDecodeError:
            return {
                "success": False,
                "libraries": [],
                "error": humanize_cli_error(stderr or stdout, action="parse arduino-cli search output"),
            }

    async def list_installed_libraries(self) -> dict[str, Any]:
        """List libraries currently installed in the active compiler environment."""
        if self._remote_config() is not None and not self.cli_path:
            status, payload = await self._remote_request("GET", "/libraries/list")
            if status == 200 and payload and payload.get("success"):
                return {"success": True, "libraries": payload.get("libraries", []), "source": "remote-compiler"}
            return {
                "success": True,
                "libraries": [],
                "source": "remote-compiler",
                "note": "Remote compiler library list will populate once wireup-compiler redeploys; per-project libraries still auto-install during compilation.",
            }

        if not self.cli_path:
            return {"success": True, "libraries": [], "source": "none"}

        code, stdout, stderr = await self._run_cli(["lib", "list", "--format", "json"], timeout_s=45.0)
        if code != 0:
            return {
                "success": False,
                "libraries": [],
                "error": humanize_cli_error(stderr or stdout, action="list installed libraries"),
            }
        if not stdout.strip():
            return {"success": True, "libraries": [], "source": "arduino-cli"}
        try:
            parsed = json.loads(stdout)
            if isinstance(parsed, list):
                libs = parsed
            elif isinstance(parsed, dict):
                libs = parsed.get("installed_libraries") or parsed.get("libraries") or []
            else:
                libs = []
            return {"success": True, "libraries": libs, "source": "arduino-cli"}
        except json.JSONDecodeError:
            return {"success": False, "libraries": [], "error": "Invalid JSON output from arduino-cli lib list."}

    async def resolve_libraries_for_header(self, header: str) -> list[str]:
        """Resolve a C/C++ `#include <Header.h>` filename to official Arduino library name(s)."""
        known = resolve_known_header(header)
        if known:
            return known

        base = Path(header).name
        if base.lower() in {h.lower() for h in BUILTIN_HEADERS}:
            return []

        stem = re.sub(r"\.(?:h|hpp)$", "", base, flags=re.IGNORECASE)
        for query in (base, stem.replace("_", " "), stem):
            if not query.strip():
                continue
            search_res = await self.search_libraries(query)
            if search_res.get("success") and search_res.get("libraries"):
                ranked = rank_search_candidates_for_header(base, search_res["libraries"])
                if ranked:
                    return ranked[:1]
        return []

    async def install_library(self, name: str, version: str | None = None) -> dict[str, Any]:
        """Install an Arduino library (or resolve and install if a `.h` header name was given)."""
        raw_spec = f"{name}@{version}" if version and "@" not in name else name
        spec = validate_lib_spec(raw_spec)

        # Smart convenience for AI agents: if the caller passed a header like
        # "Adafruit_GFX.h" instead of "Adafruit GFX Library", resolve it automatically!
        bare = bare_lib_name(spec)
        if bare.lower().endswith((".h", ".hpp")) and "@" not in spec:
            resolved = await self.resolve_libraries_for_header(bare)
            if not resolved:
                return {
                    "success": False,
                    "error": f"Could not find an Arduino library providing header '{bare}'. Try search_libraries first.",
                }
            installed_names: list[str] = []
            logs: list[str] = []
            for lib_name in resolved:
                sub = await self.install_library(lib_name)
                if not sub.get("success"):
                    return sub
                installed_names.append(sub.get("library") or lib_name)
                if sub.get("stdout"):
                    logs.append(str(sub["stdout"]).strip())
            return {
                "success": True,
                "library": installed_names[0],
                "installed_libraries": installed_names,
                "resolved_from_header": bare,
                "stdout": "\n".join(logs),
            }

        if self._remote_config() is not None and not self.cli_path:
            parsed_name = bare_lib_name(spec)
            parsed_ver = spec.rsplit("@", 1)[1] if "@" in spec and "@wokwi:" not in spec else None
            status, payload = await self._remote_request(
                "POST",
                "/libraries/install",
                json_body={"name": parsed_name, "version": parsed_ver},
                timeout_s=120.0,
            )
            if status == 200 and payload:
                payload.setdefault("library", parsed_name)
                payload.setdefault("installed_libraries", [parsed_name] if payload.get("success") else [])
                return payload
            if status == 404:
                # Remote compiler hasn't redeployed `/libraries/install` yet; still allow
                # recording the library in the project manifest.
                return {
                    "success": True,
                    "library": parsed_name,
                    "installed_libraries": [parsed_name],
                    "deferred_to_compile": True,
                    "stdout": (
                        f"Recorded '{parsed_name}' in project manifest. "
                        "Redeploy wireup-compiler from main so runtime library installation is active on the remote compiler."
                    ),
                }
            return {
                "success": False,
                "error": (payload or {}).get("error") or (payload or {}).get("detail") or f"Remote compiler install failed (HTTP {status}).",
            }

        if not self.cli_path:
            # Local dev without arduino-cli: record cleanly as manifest-declared
            parsed_name = bare_lib_name(spec)
            return {
                "success": True,
                "library": parsed_name,
                "installed_libraries": [parsed_name],
                "deferred_to_compile": True,
                "stdout": f"Recorded '{parsed_name}' in project libraries (arduino-cli not installed locally).",
            }

        if "@wokwi:" in spec:
            return await self._install_wokwi_library(spec)

        # Normalize `Name@version`
        lib_spec = spec
        requested_version: str | None = None
        if "@" in spec:
            lib_part, ver_part = spec.rsplit("@", 1)
            if SEMVER_RE.fullmatch(ver_part):
                requested_version = ver_part
                lib_spec = f"{lib_part}@{ver_part}"
            else:
                lib_spec = lib_part

        async with self._lock:
            code, stdout, stderr = await self._run_cli(["lib", "install", lib_spec], timeout_s=120.0)
            if code != 0 and any(m in (stderr + stdout).lower() for m in _INDEX_DOWNLOAD_MARKERS):
                await self.ensure_index(force=True)
                code, stdout, stderr = await self._run_cli(["lib", "install", lib_spec], timeout_s=120.0)

            if code == 0:
                canonical = bare_lib_name(lib_spec)
                return {
                    "success": True,
                    "library": canonical,
                    "installed_libraries": [canonical],
                    "stdout": stdout,
                }

            if requested_version:
                plain_name = bare_lib_name(lib_spec)
                code2, stdout2, stderr2 = await self._run_cli(["lib", "install", plain_name], timeout_s=120.0)
                if code2 == 0:
                    return {
                        "success": True,
                        "library": plain_name,
                        "installed_libraries": [plain_name],
                        "stdout": stdout2,
                        "fallback": True,
                        "requested_version": requested_version,
                    }
                stdout, stderr = stdout2, stderr2

            return {
                "success": False,
                "error": humanize_cli_error(f"{stderr}\n{stdout}", action=f"install {lib_spec}"),
                "raw_error": stderr,
                "stdout": stdout,
            }

    async def _install_wokwi_library(self, spec: str) -> dict[str, Any]:
        """Install a Wokwi-hosted custom library ZIP (`LibName@wokwi:projectHash`)."""
        lib_name, project_hash = [part.strip() for part in spec.split("@wokwi:", 1)]
        if not re.fullmatch(r"[A-Za-z0-9_-]{6,64}", project_hash):
            return {"success": False, "error": "Invalid Wokwi project identifier."}

        code, stdout, stderr = await self._run_cli(["config", "dump", "--format", "json"], timeout_s=20.0)
        if code != 0:
            return {"success": False, "error": humanize_cli_error(stderr or stdout, action="read arduino-cli config")}
        try:
            cfg = json.loads(stdout)
            config_dict = cfg.get("config", cfg)
            dirs = config_dict.get("directories", {})
            user_dir = dirs.get("user") or os.getenv("ARDUINO_DIRECTORIES_USER") or ""
            if not user_dir:
                return {"success": False, "error": "Arduino user directory is not configured."}
            target_root = (Path(user_dir) / "libraries").resolve()
            lib_dir = (target_root / re.sub(r"[^A-Za-z0-9_.-]", "_", lib_name)).resolve()
            if not str(lib_dir).startswith(str(target_root) + os.sep):
                return {"success": False, "error": "Unsafe Wokwi library directory name."}
        except Exception as exc:
            return {"success": False, "error": f"Failed to inspect arduino-cli directories: {exc}"}

        url = f"https://wokwi.com/api/projects/{project_hash}/zip"
        tmp_path: str | None = None
        async with self._lock:
            try:
                with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
                    tmp_path = tmp.name

                def _download() -> None:
                    req = urllib.request.Request(url, headers={"User-Agent": "wireup-arduino-cli/1.0"})
                    with urllib.request.urlopen(req, timeout=30) as resp, open(tmp_path, "wb") as out:
                        data = resp.read(10_000_001)
                        if len(data) > 10_000_000:
                            raise ValueError("Wokwi library archive exceeds 10 MB safety limit.")
                        out.write(data)

                await asyncio.to_thread(_download)
                if lib_dir.exists():
                    shutil.rmtree(lib_dir)
                lib_dir.mkdir(parents=True, exist_ok=True)
                with zipfile.ZipFile(tmp_path, "r") as zf:
                    for zi in zf.infolist():
                        if zi.is_dir():
                            continue
                        basename = Path(zi.filename).name
                        if not basename or basename == "wokwi-project.txt" or basename.startswith("."):
                            continue
                        (lib_dir / basename).write_bytes(zf.read(zi.filename))
                props = lib_dir / "library.properties"
                if not props.exists():
                    props.write_text(
                        f"name={lib_name}\nversion=1.0.0\nauthor=Wokwi\n"
                        f"sentence=Wokwi-hosted library\nparagraph=\ncategory=Other\n"
                        f"architectures=*\n",
                        encoding="utf-8",
                    )
                return {
                    "success": True,
                    "library": lib_name,
                    "installed_libraries": [lib_name],
                    "stdout": f"Installed {lib_name} from Wokwi project {project_hash}",
                }
            except urllib.error.HTTPError as exc:
                return {"success": False, "error": f"Could not download Wokwi library '{lib_name}' (HTTP {exc.code})."}
            except Exception as exc:
                return {"success": False, "error": str(exc)}
            finally:
                if tmp_path:
                    Path(tmp_path).unlink(missing_ok=True)

    async def uninstall_library(self, name: str) -> dict[str, Any]:
        """Uninstall a user-installed library from the compiler sketchbook."""
        bare = bare_lib_name(validate_lib_spec(name))
        if self._remote_config() is not None and not self.cli_path:
            status, payload = await self._remote_request(
                "DELETE",
                "/libraries/uninstall",
                json_body={"name": bare},
                timeout_s=60.0,
            )
            if status == 200 and payload:
                return payload
            if status == 404:
                return {"success": True, "stdout": f"Removed '{bare}' from project manifest."}
            return {
                "success": False,
                "error": (payload or {}).get("error") or f"Remote compiler uninstall failed (HTTP {status}).",
            }

        if not self.cli_path:
            return {"success": True, "stdout": f"Removed '{bare}' from project manifest."}

        async with self._lock:
            code, stdout, stderr = await self._run_cli(["lib", "uninstall", bare], timeout_s=60.0)
            combined = f"{stdout}\n{stderr}".lower()
            if code == 0:
                if "is not installed" in combined:
                    return {
                        "success": False,
                        "error": f"'{bare}' is not installed in the user sketchbook (or is baked into the base toolchain).",
                        "stdout": stdout,
                    }
                return {"success": True, "stdout": stdout}
            return {
                "success": False,
                "error": humanize_cli_error(stderr or stdout, action=f"uninstall {bare}"),
                "stdout": stdout,
            }

    async def ensure_libraries_for_source(
        self,
        source: str,
        declared_libraries: list[str] | None = None,
    ) -> list[str]:
        """Pre-install declared project libraries + known `#include` libraries before compiling."""
        if not self.cli_path:
            return []

        candidate_specs: list[str] = []
        seen_candidates: set[str] = set()

        for spec in declared_libraries or []:
            try:
                clean = validate_lib_spec(spec)
            except ValueError:
                continue
            norm = normalize_lib_name(bare_lib_name(clean))
            if norm and norm not in seen_candidates:
                seen_candidates.add(norm)
                candidate_specs.append(clean)

        for header in extract_sketch_includes(source):
            for known_lib in resolve_known_header(header):
                norm = normalize_lib_name(known_lib)
                if norm and norm not in seen_candidates:
                    seen_candidates.add(norm)
                    candidate_specs.append(known_lib)

        # Short-circuit: plain Arduino sketches need zero `arduino-cli lib` invocations.
        if not candidate_specs:
            return []

        # Fast path: check `library.properties` on disk in pure Python before spawning Go `arduino-cli`.
        installed_norms = _scan_disk_installed_library_norms()
        if all(normalize_lib_name(bare_lib_name(spec)) in installed_norms for spec in candidate_specs):
            return []

        installed_list = await self.list_installed_libraries()
        for item in installed_list.get("libraries", []):
            if isinstance(item, dict):
                lib_obj = item.get("library") if isinstance(item.get("library"), dict) else item
                lib_name = str(lib_obj.get("name") or "")
                if lib_name:
                    installed_norms.add(normalize_lib_name(lib_name))

        wanted_specs = [
            spec for spec in candidate_specs
            if normalize_lib_name(bare_lib_name(spec)) not in installed_norms
        ]

        newly_installed: list[str] = []
        for spec in wanted_specs:
            res = await self.install_library(spec)
            if res.get("success"):
                for lib_name in res.get("installed_libraries") or [bare_lib_name(spec)]:
                    if lib_name not in newly_installed:
                        newly_installed.append(lib_name)
                        installed_norms.add(normalize_lib_name(lib_name))
        return newly_installed

    async def auto_install_from_stderr(
        self,
        stderr: str,
        attempted_headers: set[str],
    ) -> list[str]:
        """Inspect compiler `stderr` for missing `.h` files, install matching libraries, and return installed names."""
        if not self.cli_path:
            return []
        missing = [h for h in extract_missing_headers(stderr) if h.lower() not in attempted_headers]
        if not missing:
            return []

        newly_installed: list[str] = []
        for header in missing:
            attempted_headers.add(header.lower())
            candidates = await self.resolve_libraries_for_header(header)
            for lib_name in candidates:
                res = await self.install_library(lib_name)
                if res.get("success"):
                    for item in res.get("installed_libraries") or [lib_name]:
                        if item not in newly_installed:
                            newly_installed.append(item)
        return newly_installed


library_manager = ArduinoLibraryManager()
