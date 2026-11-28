# Build context: repository root. These installs run on Render, not locally.
FROM python:3.12-slim-bookworm

ARG ARDUINO_CLI_VERSION=1.2.2
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    HOME=/home/compiler \
    GOGC=40 \
    GOMEMLIMIT=300MiB \
    ARDUINO_CLI_PATH=/usr/local/bin/arduino-cli \
    ARDUINO_DIRECTORIES_DATA=/opt/arduino/data \
    ARDUINO_DIRECTORIES_USER=/opt/arduino/user \
    ARDUINO_DIRECTORIES_DOWNLOADS=/tmp/arduino-downloads \
    ARDUINO_BUILD_CACHE_PATH=/tmp/arduino-cache

WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl xz-utils libstdc++6 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 compiler \
    && mkdir -p /opt/arduino/data /opt/arduino/user && chown -R compiler:compiler /opt/arduino

# Pinned linux/amd64 release; verify against its published checksum manifest.
RUN set -eu; \
    test "$(dpkg --print-architecture)" = amd64; \
    cd /tmp; \
    archive="arduino-cli_${ARDUINO_CLI_VERSION}_Linux_64bit.tar.gz"; \
    release="https://github.com/arduino/arduino-cli/releases/download/v${ARDUINO_CLI_VERSION}"; \
    curl -fSL --retry 3 "$release/$archive" -o "$archive"; \
    curl -fSL --retry 3 "$release/${ARDUINO_CLI_VERSION}-checksums.txt" -o checksums.txt; \
    grep "  $archive\$" checksums.txt > cli.sha256; \
    sha256sum -c cli.sha256; \
    tar -xzf "$archive" -C /usr/local/bin arduino-cli; \
    rm "$archive" checksums.txt cli.sha256

COPY deployment/remote-compile/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY backend/__init__.py /app/backend/
COPY backend/wireup/__init__.py /app/backend/wireup/
COPY backend/wireup/firmware/arduino_libraries.py backend/wireup/firmware/compile_service.py /app/backend/wireup/firmware/
RUN python -c "import backend.wireup.firmware.compile_service, backend.wireup.firmware.arduino_libraries; print('WireUp compiler modules verified')"

USER compiler
# Pre-bake AVR core, Arduino library index, and common display/sensor/actuator
# libraries so typical sketches compile instantaneously on cold start, while
# keeping `/opt/arduino/data` + `/opt/arduino/user` writable so any of the
# remaining 7,000+ libraries in the Arduino Library Index can be searched and
# auto-installed at runtime via `/libraries/*` or `/compile`.
RUN set -eu; \
    arduino-cli core update-index; \
    arduino-cli core install arduino:avr@1.8.6; \
    arduino-cli lib update-index; \
    arduino-cli lib install "Servo@1.2.2" "LiquidCrystal@1.0.7"; \
    for lib in \
        "LiquidCrystal I2C" \
        "Adafruit BusIO" \
        "Adafruit GFX Library" \
        "Adafruit SSD1306" \
        "Adafruit SH110X" \
        "Adafruit Unified Sensor" \
        "DHT sensor library" \
        "Adafruit NeoPixel" \
        "FastLED" \
        "Keypad" \
        "OneWire" \
        "DallasTemperature" \
        "RTClib" \
        "U8g2" \
        "IRremote" \
        "TM1637" \
        "NewPing" \
        "AccelStepper" \
        "LedControl" \
        "MD_MAX72XX" \
        "HX711 Arduino Library" \
        "MFRC522" \
        "MPU6050" \
        "ArduinoJson"; \
    do \
        arduino-cli lib install "$lib" || echo "warn: skipped pre-bake for $lib (will auto-install on demand)"; \
    done; \
    arduino-cli version && arduino-cli core list; \
    rm -rf /tmp/arduino-downloads /tmp/arduino-cache
EXPOSE 10000
CMD ["sh", "-c", "exec uvicorn backend.wireup.firmware.compile_service:app --host 0.0.0.0 --port ${PORT:-10000} --workers 1 --no-access-log --limit-concurrency 16 --timeout-keep-alive 5 --timeout-graceful-shutdown 5"]
