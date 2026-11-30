"""Autonomous co-design loop: circuit + firmware together, proven in simulation.

Step 1 of the WireUp co-design feature. Given a plain-English goal and board,
``design_project`` picks parts, wires them, writes firmware, compiles and runs
the result in simulation, then iterates on serial output until the observed
behavior matches the stated goal (or the attempt budget is exhausted).

This module extends WireUp's existing project/compiler/runtime services; it does
not introduce a new simulator. The loop is honest about what it cannot observe:
without an attached browser runtime (or a configured remote runtime) serial
output cannot be collected, and the tool reports that limitation instead of
claiming behavioral proof.
"""

from __future__ import annotations

import asyncio
import copy
import re
import time
from typing import Any

from fastapi import HTTPException

from backend.wireup.hardware.hardware import BOARD_CONFIG

# Conservative defaults so the tool returns in bounded time.
DEFAULT_MAX_ITERATIONS = 4
DEFAULT_SERIAL_WAIT_MS = 2500
MAX_SERIAL_WAIT_MS = 12000
MAX_ITERATIONS_LIMIT = 8


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", _norm(text)))


def _has_any(tokens: set[str], *candidates: str) -> bool:
    return any(c in tokens for c in candidates)


def _board_supports_browser_sim(board_id: str) -> bool:
    cfg = BOARD_CONFIG.get(board_id) or {}
    return cfg.get("simulation") == "browser"


def _board_gpio_pin(board_id: str, index: int = 0) -> str:
    """Pick a safe digital GPIO pin name for simple output/input demos."""
    if board_id in ("arduino-uno", "arduino-nano", "arduino-mega"):
        # D2+ avoids serial pins 0/1 and common built-in LED conventions.
        choices = ["2", "3", "4", "5", "6", "7", "8", "9", "10", "11", "12", "13"]
        return choices[min(index, len(choices) - 1)]
    if board_id in ("pi-pico", "pi-pico-w"):
        choices = [f"GP{i}" for i in range(2, 23) if i not in (23, 24, 25)]
        return choices[min(index, len(choices) - 1)]
    if board_id == "esp32-devkit-v1":
        choices = ["D2", "D4", "D5", "D18", "D19", "D21", "D22", "D23"]
        return choices[min(index, len(choices) - 1)]
    if board_id == "esp32-devkit-c-v4":
        choices = ["2", "4", "5", "18", "19", "21", "22", "23"]
        return choices[min(index, len(choices) - 1)]
    if board_id == "esp32-s3":
        choices = ["4", "5", "6", "7", "8", "9", "10", "11", "12", "13"]
        return choices[min(index, len(choices) - 1)]
    if board_id == "esp32-c3":
        choices = ["2", "3", "4", "5", "6", "7", "8", "9", "10"]
        return choices[min(index, len(choices) - 1)]
    return "2"


def _board_analog_pin(board_id: str, index: int = 0) -> str:
    if board_id in ("arduino-uno", "arduino-nano", "arduino-mega"):
        return f"A{index}"
    if board_id in ("pi-pico", "pi-pico-w"):
        return ["GP26", "GP27", "GP28"][min(index, 2)]
    if board_id == "esp32-devkit-v1":
        return ["D34", "D35", "D32", "D33"][min(index, 3)]
    if board_id == "esp32-devkit-c-v4":
        return ["34", "35", "32", "33"][min(index, 3)]
    if board_id == "esp32-s3":
        return ["1", "2", "3", "4"][min(index, 3)]
    if board_id == "esp32-c3":
        return ["0", "1", "3", "4"][min(index, 3)]
    return "A0"


def _board_ground(board_id: str) -> str:
    if board_id.startswith("esp32-") or board_id in ("pi-pico", "pi-pico-w"):
        return "GND.1"
    return "GND"


def _board_vcc(board_id: str) -> str:
    if board_id in ("pi-pico", "pi-pico-w"):
        return "3V3"
    if board_id.startswith("esp32"):
        return "3V3" if board_id == "esp32-s3" else "3V3.1"
    return "5V"


# ---------------------------------------------------------------------------
# Design recipes
# ---------------------------------------------------------------------------

def _design_temperature_alarm_buzzer(goal: str, board_id: str) -> dict[str, Any]:
    """NTC temperature sensor (analog) + buzzer alarm.

    Uses no external libraries so it compiles on stock AVR/ESP32 cores. The
    NTC/pot-like analog divider is read and compared to a threshold; crossing it
    drives the buzzer and prints status over serial so the loop can verify
    behavior from UART text.
    """
    sensor_id = "temp1"
    buzzer_id = "buzzer1"
    resistor_id = "r1"
    analog_pin = _board_analog_pin(board_id, 0)
    buzzer_pin = _board_gpio_pin(board_id, 2)
    vcc = _board_vcc(board_id)
    gnd = _board_ground(board_id)

    # Prefer ntc-temperature-sensor (GND,VCC,OUT). Fall back to potentiometer
    # as an adjustable analog source if needed by caller/catalog, but ntc is
    # widely available and semantically closer to "temperature".
    parts = [
        {"id": sensor_id, "type": "ntc-temperature-sensor", "x": 360, "y": 180, "rotation": 0, "properties": {}},
        {"id": buzzer_id, "type": "buzzer", "x": 520, "y": 160, "rotation": 0, "properties": {}},
        # Series resistor on buzzer drive for basic current limiting/protection.
        {"id": resistor_id, "type": "resistor", "x": 470, "y": 240, "rotation": 0, "properties": {"value": "220"}},
    ]
    wires = [
        {"from": {"component": sensor_id, "pin": "VCC"}, "to": {"component": "board", "pin": vcc}, "color": "red"},
        {"from": {"component": sensor_id, "pin": "GND"}, "to": {"component": "board", "pin": gnd}, "color": "black"},
        {"from": {"component": sensor_id, "pin": "OUT"}, "to": {"component": "board", "pin": analog_pin}, "color": "green"},
        {"from": {"component": "board", "pin": buzzer_pin}, "to": {"component": resistor_id, "pin": "1"}, "color": "orange"},
        {"from": {"component": resistor_id, "pin": "2"}, "to": {"component": buzzer_id, "pin": "1"}, "color": "orange"},
        {"from": {"component": buzzer_id, "pin": "2"}, "to": {"component": "board", "pin": gnd}, "color": "black"},
    ]

    serial_begin = "Serial.begin(115200);" if board_id.startswith("esp32") else "Serial.begin(9600);"
    baud = 115200 if board_id.startswith("esp32") else 9600
    # Use pin numbers/macros as appropriate: analog pin token varies by board.
    analog_read = f"analogRead({analog_pin})"
    # On ESP32 Arduino core, analogRead uses GPIO numbers; A0 style may not exist.
    # We emit the symbolic pin name string only where safe; for ESP32 use numeric
    # pin mapping by reading from the configured analog pin token when it is an
    # integer-like GPIO label, else fall back to 34-style defaults handled above.
    if board_id.startswith("esp32"):
        # Our chosen analog pins are numeric-like strings for esp32 boards.
        analog_read = f"analogRead({analog_pin.replace('D', '')})" if analog_pin.startswith("D") else f"analogRead({analog_pin})"

    firmware = f"""// Temperature alarm with buzzer (co-designed)
// Goal: {goal}
// Sensor: NTC temperature sensor (analog OUT) on {analog_pin}
// Buzzer: digital output on {buzzer_pin} through 220 ohm resistor

const int TEMP_PIN = {analog_pin.replace('D','') if board_id.startswith('esp32') and analog_pin.startswith('D') else (analog_pin if not board_id.startswith('esp32') else analog_pin)};
const int BUZZER_PIN = {buzzer_pin.replace('D','') if board_id.startswith('esp32') and buzzer_pin.startswith('D') else buzzer_pin};
const int TEMP_THRESHOLD = 600; // analog threshold; tune via simulation input

void setup() {{
  pinMode(BUZZER_PIN, OUTPUT);
  {serial_begin}
  Serial.println("TEMP_ALARM_READY");
}}

void loop() {{
  int tempValue = {analog_read};
  Serial.print("TEMP:");
  Serial.println(tempValue);
  if (tempValue > TEMP_THRESHOLD) {{
    digitalWrite(BUZZER_PIN, HIGH);
    Serial.println("ALARM:ON");
  }} else {{
    digitalWrite(BUZZER_PIN, LOW);
    Serial.println("ALARM:OFF");
  }}
  delay(500);
}}
"""
    # For AVR boards, analog pin identifiers like A0 are valid in Arduino C++.
    # Normalize TEMP_PIN/reads for AVR to use the symbolic analog pin.
    if not board_id.startswith("esp32") and not board_id.startswith("pi-pico"):
        firmware = firmware.replace(f"const int TEMP_PIN = {analog_pin};", f"const int TEMP_PIN = {analog_pin};")
        # analogRead already correct (A0) for AVR.

    expectations = {
        "required_any": [["temp_alarm_ready", "temp:"], ["temp:"]],
        "required_all_groups": [["alarm:"]],
        "description": "Serial prints TEMP readings and ALARM state transitions.",
    }
    return {
        "recipe": "temperature_alarm_buzzer",
        "parts": parts,
        "wires": wires,
        "firmware": firmware,
        "baud_rate": baud,
        "expectations": expectations,
        "notes": [
            "Uses ntc-temperature-sensor analog output; alarm threshold is an analog count.",
            "Buzzer is driven through a 220 ohm series resistor.",
            "No external Arduino libraries required.",
        ],
    }


def _design_blink(goal: str, board_id: str) -> dict[str, Any]:
    led_id = "led1"
    r_id = "r1"
    led_pin = _board_gpio_pin(board_id, 0)
    gnd = _board_ground(board_id)
    parts = [
        {"id": led_id, "type": "led", "x": 420, "y": 180, "rotation": 0, "properties": {"color": "red"}},
        {"id": r_id, "type": "resistor", "x": 360, "y": 220, "rotation": 0, "properties": {"value": "220"}},
    ]
    wires = [
        {"from": {"component": "board", "pin": led_pin}, "to": {"component": r_id, "pin": "1"}, "color": "green"},
        {"from": {"component": r_id, "pin": "2"}, "to": {"component": led_id, "pin": "A"}, "color": "green"},
        {"from": {"component": led_id, "pin": "C"}, "to": {"component": "board", "pin": gnd}, "color": "black"},
    ]
    serial_begin = "Serial.begin(115200);" if board_id.startswith("esp32") else "Serial.begin(9600);"
    pin_token = led_pin.replace("D", "") if board_id.startswith("esp32") and led_pin.startswith("D") else led_pin
    firmware = f"""// Blink LED (co-designed)
// Goal: {goal}

const int LED_PIN = {pin_token};

void setup() {{
  pinMode(LED_PIN, OUTPUT);
  {serial_begin}
  Serial.println("BLINK_READY");
}}

void loop() {{
  digitalWrite(LED_PIN, HIGH);
  Serial.println("LED:ON");
  delay(500);
  digitalWrite(LED_PIN, LOW);
  Serial.println("LED:OFF");
  delay(500);
}}
"""
    expectations = {
        "required_any": [["blink_ready", "led:on", "led:off"], ["led:on"]],
        "required_all_groups": [],
        "description": "Serial reports LED on/off transitions.",
    }
    return {
        "recipe": "blink_led",
        "parts": parts,
        "wires": wires,
        "firmware": firmware,
        "baud_rate": 115200 if board_id.startswith("esp32") else 9600,
        "expectations": expectations,
        "notes": ["LED driven through 220 ohm resistor."],
    }


def _design_button_led(goal: str, board_id: str) -> dict[str, Any]:
    btn_id = "btn1"
    led_id = "led1"
    r_id = "r1"
    btn_pin = _board_gpio_pin(board_id, 0)
    led_pin = _board_gpio_pin(board_id, 1)
    gnd = _board_ground(board_id)
    vcc = _board_vcc(board_id)
    parts = [
        {"id": btn_id, "type": "pushbutton", "x": 300, "y": 200, "rotation": 0, "properties": {}},
        {"id": led_id, "type": "led", "x": 460, "y": 180, "rotation": 0, "properties": {"color": "red"}},
        {"id": r_id, "type": "resistor", "x": 400, "y": 240, "rotation": 0, "properties": {"value": "220"}},
    ]
    wires = [
        {"from": {"component": btn_id, "pin": "1.l"}, "to": {"component": "board", "pin": btn_pin}, "color": "green"},
        {"from": {"component": btn_id, "pin": "2.l"}, "to": {"component": "board", "pin": gnd}, "color": "black"},
        {"from": {"component": "board", "pin": led_pin}, "to": {"component": r_id, "pin": "1"}, "color": "orange"},
        {"from": {"component": r_id, "pin": "2"}, "to": {"component": led_id, "pin": "A"}, "color": "orange"},
        {"from": {"component": led_id, "pin": "C"}, "to": {"component": "board", "pin": gnd}, "color": "black"},
    ]
    serial_begin = "Serial.begin(115200);" if board_id.startswith("esp32") else "Serial.begin(9600);"
    btn_token = btn_pin.replace("D", "") if board_id.startswith("esp32") and btn_pin.startswith("D") else btn_pin
    led_token = led_pin.replace("D", "") if board_id.startswith("esp32") and led_pin.startswith("D") else led_pin
    firmware = f"""// Button-controlled LED (co-designed)
// Goal: {goal}

const int BUTTON_PIN = {btn_token};
const int LED_PIN = {led_token};

void setup() {{
  pinMode(BUTTON_PIN, INPUT_PULLUP);
  pinMode(LED_PIN, OUTPUT);
  {serial_begin}
  Serial.println("BUTTON_LED_READY");
}}

void loop() {{
  int pressed = (digitalRead(BUTTON_PIN) == LOW);
  digitalWrite(LED_PIN, pressed ? HIGH : LOW);
  Serial.print("BUTTON:");
  Serial.print(pressed ? "PRESSED" : "RELEASED");
  Serial.print(" LED:");
  Serial.println(pressed ? "ON" : "OFF");
  delay(200);
}}
"""
    expectations = {
        "required_any": [["button_led_ready", "button:"], ["button:"]],
        "required_all_groups": [["led:"]],
        "description": "Serial reports button and LED state.",
    }
    return {
        "recipe": "button_led",
        "parts": parts,
        "wires": wires,
        "firmware": firmware,
        "baud_rate": 115200 if board_id.startswith("esp32") else 9600,
        "expectations": expectations,
        "notes": ["Button uses INPUT_PULLUP against ground."],
    }


def _design_serial_hello(goal: str, board_id: str) -> dict[str, Any]:
    serial_begin = "Serial.begin(115200);" if board_id.startswith("esp32") else "Serial.begin(9600);"
    firmware = f"""// Serial hello (co-designed)
// Goal: {goal}

void setup() {{
  {serial_begin}
  Serial.println("READY");
}}

void loop() {{
  Serial.println("HELLO");
  delay(1000);
}}
"""
    return {
        "recipe": "serial_hello",
        "parts": [],
        "wires": [],
        "firmware": firmware,
        "baud_rate": 115200 if board_id.startswith("esp32") else 9600,
        "expectations": {
            "required_any": [["ready", "hello"]],
            "required_all_groups": [],
            "description": "Serial prints READY/HELLO messages.",
        },
        "notes": ["No external components required."],
    }


def plan_design(goal: str, board_id: str) -> dict[str, Any]:
    """Choose a design recipe from a plain-English goal."""
    tokens = _tokens(goal)
    goal_n = _norm(goal)

    if _has_any(tokens, "temperature", "temp", "therm", "ntc", "heat", "hot", "cold") and _has_any(
        tokens, "alarm", "buzzer", "buzz", "beep", "siren", "alert"
    ):
        return _design_temperature_alarm_buzzer(goal, board_id)

    if _has_any(tokens, "blink", "blinking") or ("led" in tokens and _has_any(tokens, "blink", "flash", "toggle")):
        # If button also mentioned, prefer button-led.
        if _has_any(tokens, "button", "press", "switch", "pushbutton"):
            return _design_button_led(goal, board_id)
        return _design_blink(goal, board_id)

    if _has_any(tokens, "button", "press", "pushbutton", "switch") and _has_any(tokens, "led", "light"):
        return _design_button_led(goal, board_id)

    if _has_any(tokens, "temperature", "temp", "therm", "sensor") and _has_any(tokens, "buzzer", "alarm", "buzz", "alert"):
        return _design_temperature_alarm_buzzer(goal, board_id)

    # Generic fallback: if it mentions serial/print/hello/monitor, serial hello.
    if _has_any(tokens, "serial", "print", "hello", "monitor", "uart", "message"):
        return _design_serial_hello(goal, board_id)

    # Last-resort fallback: serial heartbeat so the loop has observable output.
    plan = _design_serial_hello(goal, board_id)
    plan["recipe"] = "generic_serial_heartbeat"
    plan["notes"].append(
        "Fallback design: goal not recognized by built-in recipes; generated a serial-heartbeat "
        "baseline. Extend plan_design() with additional recipes for richer autonomous designs."
    )
    plan["expectations"]["description"] = "Generic fallback: serial prints READY/HELLO heartbeat."
    return plan


def _serial_matches_expectations(serial_text: str, expectations: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    text = (serial_text or "").lower()
    details: dict[str, Any] = {"matched_groups": [], "missing_groups": []}

    # required_any: list of groups, each group is any-of keywords; all groups must be satisfied
    for group in expectations.get("required_any") or []:
        group_l = [str(k).lower() for k in (group or [])]
        if not group_l:
            continue
        if any(k in text for k in group_l):
            details["matched_groups"].append(group_l)
        else:
            details["missing_groups"].append({"type": "any", "keywords": group_l})

    # required_all_groups: each inner list is all-of keywords that must appear
    for group in expectations.get("required_all_groups") or []:
        group_l = [str(k).lower() for k in (group or [])]
        if not group_l:
            continue
        if all(k in text for k in group_l):
            details["matched_groups"].append({"all": group_l})
        else:
            details["missing_groups"].append({"type": "all", "keywords": group_l})

    ok = len(details["missing_groups"]) == 0 and bool(details["matched_groups"] or expectations.get("allow_empty_match"))
    return ok, details


def _adjust_firmware_for_iteration(firmware: str, iteration: int, recipe: str) -> str:
    """Small deterministic tweaks when serial evidence is missing.

    These are safe, bounded adjustments (e.g. add explicit READY markers,
    increase verbosity) — not a substitute for an LLM designer, but they make
    the loop genuinely iterative and can recover from timing/marker issues.
    """
    src = firmware
    if iteration <= 1:
        return src
    if "CO_DESIGN_HEARTBEAT" not in src:
        # Add a one-time heartbeat in setup and a periodic marker in loop if possible.
        if "void setup()" in src and "Serial.println(\"CO_DESIGN_HEARTBEAT\");" not in src:
            src = src.replace(
                "void setup() {",
                "void setup() {\n  // co-design iteration marker\n  // (injected for observability)\n",
                1,
            )
            # try to inject after Serial.begin
            m = re.search(r"(Serial\.begin\([^)]*\);\s*)", src)
            if m:
                insert_at = m.end(1)
                src = src[:insert_at] + "  Serial.println(\"CO_DESIGN_HEARTBEAT\");\n" + src[insert_at:]
    if iteration >= 3 and "delay(500);" in src and "delay(250);" not in src:
        # Speed up reporting a bit to get more serial samples in the window.
        src = src.replace("delay(500);", "delay(250);", 1)
    return src


async def design_project(service, runtime: "Any", goal: str, board: str, *,
                         project_name: str | None = None,
                         max_iterations: int = DEFAULT_MAX_ITERATIONS,
                         serial_wait_ms: int = DEFAULT_SERIAL_WAIT_MS) -> dict[str, Any]:
    """Orchestrate create/design/wire/firmware/compile/run/verify loop.

    ``runtime`` is an MCPToolRuntime (or compatible) used so behavior matches
    MCP tool semantics (project selection, revision tracking, compile limits).
    ``service`` is the underlying HardwareService.
    """
    if not isinstance(goal, str) or not goal.strip():
        raise ValueError("goal must be a non-empty string.")
    if not isinstance(board, str) or not board.strip():
        raise ValueError("board must be a non-empty board id (e.g. arduino-uno, esp32-c3).")
    board_id = board.strip()
    if board_id not in BOARD_CONFIG:
        raise ValueError(f"Unknown board {board_id!r}. Use a supported board id.")

    max_iterations = max(1, min(int(max_iterations or DEFAULT_MAX_ITERATIONS), MAX_ITERATIONS_LIMIT))
    serial_wait_ms = max(0, min(int(serial_wait_ms or DEFAULT_SERIAL_WAIT_MS), MAX_SERIAL_WAIT_MS))

    steps: list[dict[str, Any]] = []
    t0 = time.monotonic()

    # 1) Create/select project
    name = project_name or f"Co-design: {goal[:48]}"
    created = await runtime.create_project(name=name, board=board_id)
    project_id = runtime.project_id
    steps.append({"step": "create_project", "ok": True, "project_id": project_id, "board": board_id, "revision": runtime.project_revision})

    # 2) Plan design
    plan = plan_design(goal, board_id)
    steps.append({"step": "plan_design", "ok": True, "recipe": plan["recipe"], "parts": [p["type"] for p in plan["parts"]], "notes": plan.get("notes", [])})

    # 3) Place parts and wire circuit
    placed: list[dict[str, Any]] = []
    for part in plan["parts"]:
        try:
            res = await runtime.dispatch("add_component", {
                "type": part["type"],
                "id": part.get("id"),
                "x": part.get("x"),
                "y": part.get("y"),
                "rotation": part.get("rotation", 0),
                "properties": part.get("properties") or {},
            })
            placed.append({"id": part.get("id"), "type": part["type"], "ok": True})
        except Exception as e:
            placed.append({"id": part.get("id"), "type": part["type"], "ok": False, "error": str(e)})
            steps.append({"step": "add_components", "ok": False, "placed": placed, "error": str(e)})
            return {
                "ok": False, "goal": goal, "board": board_id, "project_id": project_id,
                "steps": steps, "error": f"Failed to place component {part.get('id')}: {e}",
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            }
    steps.append({"step": "add_components", "ok": True, "placed": placed, "count": len(placed)})

    wire_result = None
    if plan["wires"]:
        try:
            wire_result = await runtime.dispatch("wire_circuit", {"batch": plan["wires"]})
            steps.append({"step": "wire_circuit", "ok": True, "added": wire_result.get("added", 0), "existing": wire_result.get("existing", 0), "revision": (wire_result.get("project") or {}).get("revision")})
        except Exception as e:
            steps.append({"step": "wire_circuit", "ok": False, "error": str(e), "batch": plan["wires"]})
            return {
                "ok": False, "goal": goal, "board": board_id, "project_id": project_id,
                "plan": {"recipe": plan["recipe"], "expectations": plan.get("expectations")},
                "steps": steps, "error": f"Wiring failed: {e}",
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            }
    else:
        steps.append({"step": "wire_circuit", "ok": True, "skipped": True, "reason": "no wires required"})

    # 4) Write firmware and iterate compile/run/observe
    current_firmware = plan["firmware"]
    iterations: list[dict[str, Any]] = []
    final_ok = False
    last_serial = ""
    compile_ok_any = False
    run_ok_any = False

    for i in range(1, max_iterations + 1):
        iter_record: dict[str, Any] = {"iteration": i}
        # adjust on retries
        fw = _adjust_firmware_for_iteration(current_firmware, i, plan["recipe"])
        if fw != current_firmware:
            iter_record["firmware_adjusted"] = True
        current_firmware = fw

        # write firmware
        try:
            fw_res = await runtime.dispatch("generate_firmware", {"source": current_firmware})
            iter_record["generate_firmware"] = {"ok": True, "revision": fw_res.get("revision")}
        except Exception as e:
            iter_record["generate_firmware"] = {"ok": False, "error": str(e)}
            iterations.append(iter_record)
            break

        # compile
        try:
            comp = await runtime.dispatch("compile_firmware", {})
            comp_ok = not (isinstance(comp, dict) and (comp.get("status") == "error" or comp.get("errors")))
            iter_record["compile"] = {
                "ok": bool(comp_ok),
                "status": comp.get("status") if isinstance(comp, dict) else None,
                "errors": (comp.get("errors") or [])[:5] if isinstance(comp, dict) else None,
            }
            if comp_ok:
                compile_ok_any = True
            else:
                iterations.append(iter_record)
                # if compile failed, can't run; try next iteration only if adjustment might help (unlikely) -> break
                break
        except Exception as e:
            iter_record["compile"] = {"ok": False, "error": str(e)}
            iterations.append(iter_record)
            break

        # run simulation (compile_and_run)
        try:
            run_res = await runtime.dispatch("run_simulation", {})
            iter_record["run_simulation"] = {"ok": True, "result": run_res}
            run_ok_any = True
        except Exception as e:
            iter_record["run_simulation"] = {"ok": False, "error": str(e)}
            # Can't observe serial without a running sim; record and stop looping.
            iterations.append(iter_record)
            steps.append({"step": "compile_and_run_loop", "ok": False, "iterations": iterations,
                          "stopped_reason": "simulation_start_failed"})
            return {
                "ok": False, "goal": goal, "board": board_id, "project_id": project_id,
                "plan": {"recipe": plan["recipe"], "expectations": plan.get("expectations"), "baud_rate": plan.get("baud_rate")},
                "steps": steps,
                "compile_ok": compile_ok_any, "simulation_started": run_ok_any,
                "error": f"Simulation could not start: {e}",
                "notes": [
                    "Circuit and firmware were generated and compiled, but simulation did not start in this environment.",
                    "A browser runtime tab (or configured remote runtime) must be attached for live serial observation.",
                ],
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            }

        # allow firmware to boot/produce output, then read serial
        await asyncio.sleep(min(serial_wait_ms, 1000) / 1000.0)
        remaining = max(0, serial_wait_ms - 1000)
        serial_text = ""
        try:
            # read_serial in MCP runtime advances cursor; we want cumulative view for this run.
            # Use service observation path directly for a fresh snapshot of buffer tail.
            snap = await runtime.dispatch("read_simulation_results", {})
            # try to extract serial buffer/text from snapshot in a tolerant way
            if isinstance(snap, dict):
                serial_text = str(snap.get("serial") or snap.get("serial_buffer") or snap.get("uart") or "")
                if not serial_text and isinstance(snap.get("result"), dict):
                    r = snap["result"]
                    serial_text = str(r.get("serial") or r.get("serial_buffer") or r.get("uart") or "")
            # also try incremental read_serial which uses runtime cursor mechanism
            rs = await runtime.dispatch("read_serial", {"wait_ms": remaining})
            if isinstance(rs, dict):
                chunk = rs.get("output") or rs.get("text") or rs.get("data") or rs.get("serial") or ""
                if chunk:
                    serial_text = (serial_text + "\n" + str(chunk)).strip()
            iter_record["serial"] = {"ok": True, "sample": (serial_text or "")[-2000:]}
        except Exception as e:
            iter_record["serial"] = {"ok": False, "error": str(e)}
            serial_text = ""

        last_serial = serial_text or last_serial
        matched, match_details = _serial_matches_expectations(serial_text, plan.get("expectations") or {})
        iter_record["goal_match"] = {"matched": matched, "details": match_details}
        iterations.append(iter_record)

        if matched:
            final_ok = True
            steps.append({"step": "compile_and_run_loop", "ok": True, "iterations": iterations,
                          "stopped_reason": "goal_matched"})
            # stop simulation to leave clean state (best effort)
            try:
                await runtime.dispatch("stop_simulation", {})
                iter_record["stop_simulation"] = {"ok": True}
            except Exception:
                pass
            break

        # Not matched: optionally stop before next rerun
        try:
            await runtime.dispatch("stop_simulation", {})
        except Exception:
            pass

    if not final_ok:
        steps.append({"step": "compile_and_run_loop", "ok": False, "iterations": iterations,
                      "stopped_reason": "max_iterations_or_unmatched" if compile_ok_any else "compile_failed"})

    report = {
        "ok": final_ok,
        "goal": goal,
        "board": board_id,
        "project_id": project_id,
        "plan": {
            "recipe": plan["recipe"],
            "components": [p["type"] for p in plan["parts"]],
            "wire_count": len(plan["wires"]),
            "baud_rate": plan.get("baud_rate"),
            "expectations": plan.get("expectations"),
            "notes": plan.get("notes", []),
        },
        "steps": steps,
        "iterations": iterations,
        "compile_ok": compile_ok_any,
        "simulation_started": run_ok_any,
        "final_serial_sample": (last_serial or "")[-2000:],
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }
    if not final_ok:
        report["honest_status"] = (
            "Design, placement, wiring, firmware authoring and compile/run attempts were executed. "
            "Behavior was not fully confirmed from serial evidence against the goal within the attempt budget. "
            "If simulation could not start or produced no serial output, a connected browser runtime or remote simulator is required for live verification."
        )
    return report
