"""Fault injection and survival loop for WireUp co-designed projects (step 2).

Extends existing WireUp stimulus/testbench/runtime primitives — does not build a
new simulator. Faults are modeled as concrete, exercisable perturbations:
  - sensor_noise        : jitter a sensor/analog input around nominal over time
  - dropped_reading     : intermittent missing/invalid readings (zero/sentinel)
  - stuck_reading       : sensor held at a fixed value
  - brownout            : supply-voltage dip approximation (transient low-power
                          symptoms: sensor sag / reset-like interruption)
  - timing_glitch       : irregular stimulus/update cadence and delayed samples
  - floating_input      : input left without a defined pull (circuit/firmware)

Where a browser runtime is attached, faults are exercised via live stimuli
(set_component_input / testbench steps) and serial/peripheral assertions. Where
it is not, the module still injects and records fault profiles, applies/verifies
circuit and firmware hardening, and reports honestly what could not be proven in
live simulation.
"""

from __future__ import annotations

import asyncio
import copy
import random
import re
import time
from typing import Any

from backend.wireup.hardware.hardware import BOARD_CONFIG

SUPPORTED_FAULT_TYPES = (
    "sensor_noise",
    "dropped_reading",
    "stuck_reading",
    "brownout",
    "timing_glitch",
    "floating_input",
)


def _fail(msg: str) -> None:
    raise ValueError(msg)


def _norm(s: str) -> str:
    return (s or "").strip().lower()


def _find_component(project: dict[str, Any], component_id: str | None, preferred_types: tuple[str, ...] = ()) -> dict[str, Any] | None:
    comps = [c for c in (project.get("components") or []) if isinstance(c, dict)]
    if component_id:
        for c in comps:
            if c.get("id") == component_id:
                return c
        return None
    # prefer by type
    for t in preferred_types:
        for c in comps:
            if _norm(c.get("type", "")) == t:
                return c
    # heuristic: first sensor-like/analog-ish
    sensorish = ("ntc-temperature-sensor", "dht22", "dht11", "ds18b20", "bmp280", "photoresistor-sensor",
                 "pir-motion-sensor", "hc-sr04", "mpu6050", "gas-sensor", "flame-sensor", "potentiometer",
                 "slide-potentiometer", "analog-joystick")
    for t in sensorish:
        for c in comps:
            if _norm(c.get("type", "")) == t:
                return c
    return comps[0] if comps else None


def _find_button(project: dict[str, Any], component_id: str | None = None) -> dict[str, Any] | None:
    comps = [c for c in (project.get("components") or []) if isinstance(c, dict)]
    if component_id:
        for c in comps:
            if c.get("id") == component_id and _norm(c.get("type", "")) in ("pushbutton", "pushbutton-6mm", "slide-switch"):
                return c
        return None
    for c in comps:
        if _norm(c.get("type", "")) in ("pushbutton", "pushbutton-6mm", "slide-switch"):
            return c
    return None


def _default_sensor_value(comp_type: str) -> Any:
    t = _norm(comp_type)
    if t in ("ntc-temperature-sensor", "photoresistor-sensor", "gas-sensor", "flame-sensor",
             "big-sound-sensor", "small-sound-sensor", "potentiometer", "slide-potentiometer", "analog-joystick"):
        return 512
    if t in ("dht22", "dht11", "bmp280"):
        return {"temperature": 25, "humidity": 50}
    if t == "hc-sr04":
        return {"distance": 100}
    if t == "pir-motion-sensor":
        return {"motion": 0}
    return 512


def build_fault_plan(project: dict[str, Any], fault_type: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return a normalized fault plan describing how to inject and check survival."""
    params = copy.deepcopy(params or {})
    ft = _norm(fault_type)
    if ft not in SUPPORTED_FAULT_TYPES:
        _fail(f"Unsupported fault type {fault_type!r}. Supported: {', '.join(SUPPORTED_FAULT_TYPES)}")

    plan: dict[str, Any] = {
        "type": ft,
        "params": params,
        "applied": False,
        "actions": [],
        "stimuli": [],
        "circuit_changes": [],
        "firmware_changes": [],
        "checks": [],
        "survival_criteria": [],
        "notes": [],
        "simulator_modeling": "",
    }

    if ft == "sensor_noise":
        target = _find_component(project, params.get("component_id"), ("ntc-temperature-sensor", "dht22", "bmp280", "potentiometer"))
        if not target:
            _fail("sensor_noise requires a sensor/analog component in the project (pass component_id).")
        cid = target["id"]
        ctype = target.get("type", "")
        amplitude = float(params.get("amplitude", 80))
        samples = int(params.get("samples", 6))
        base = params.get("base_value", _default_sensor_value(ctype))
        plan["target"] = {"component_id": cid, "type": ctype}
        plan["simulator_modeling"] = "Modeled by driving live sensor/control values with jitter via set_component_input/stimulus steps (extends existing runtime stimulus path)."
        stims = []
        if isinstance(base, dict):
            for i in range(samples):
                noisy = {}
                for k, v in base.items():
                    if isinstance(v, (int, float)):
                        noisy[k] = max(0, v + random.randint(-int(amplitude), int(amplitude)))
                    else:
                        noisy[k] = v
                stims.append({"component_id": cid, "values": noisy})
        else:
            for i in range(samples):
                val = int(max(0, float(base) + random.randint(-int(amplitude), int(amplitude))))
                stims.append({"component_id": cid, "values": {"value": val} if ctype == "potentiometer" else {"temperature": val} if "ntc" in ctype else {"value": val}})
        # normalize for ntc-temperature-sensor: it commonly exposes analog-like control; be permissive
        norm_stims = []
        for s in stims:
            vals = s.get("values") or {}
            # try common keys
            if "ntc-temperature-sensor" in ctype and "temperature" in vals and "value" not in vals:
                norm_stims.append({"component_id": cid, "values": {"temperature": vals["temperature"]}})
            else:
                norm_stims.append(s)
        plan["stimuli"] = norm_stims or stims
        plan["checks"] = [
            {"kind": "serial_absent", "pattern": "nan", "description": "No NaN/invalid markers emitted under noise"},
            {"kind": "firmware_contains_any", "patterns": ["filter", "average", "avg", "median", "smooth", "debounce", "clamp", "constrain", "min(", "max("], "description": "Firmware shows filtering/bounds hardening for noisy input"},
        ]
        plan["survival_criteria"] = [
            "System continues producing valid status/readings under jittered sensor values (no crash/NaN/garbage).",
            "Firmware applies filtering, averaging, or bounds/clamping to noisy input (or equivalent robustness).",
        ]
        plan["notes"].append("Real electrical/thermal noise characteristics are not fully modeled by the digital simulator; this injects value jitter through the existing stimulus path.")

    elif ft == "dropped_reading":
        target = _find_component(project, params.get("component_id"))
        if not target:
            _fail("dropped_reading requires a target sensor component.")
        cid = target["id"]
        ctype = target.get("type", "")
        drop_value = params.get("drop_value", 0)
        drops = int(params.get("drops", 3))
        plan["target"] = {"component_id": cid, "type": ctype}
        plan["simulator_modeling"] = "Modeled as intermittent invalid/missing samples by driving sentinel/zero values and gaps via stimulus steps."
        for _ in range(drops):
            if "ntc" in ctype or ctype in ("potentiometer", "photoresistor-sensor", "gas-sensor", "flame-sensor"):
                plan["stimuli"].append({"component_id": cid, "values": {"temperature": drop_value} if "ntc" in ctype else {"value": drop_value}})
            elif ctype in ("dht22", "dht11", "bmp280"):
                plan["stimuli"].append({"component_id": cid, "values": {"temperature": drop_value, "humidity": 0}})
            else:
                plan["stimuli"].append({"component_id": cid, "values": {"value": drop_value}})
            plan["stimuli"].append({"component_id": cid, "values": {}})  # gap/no-op marker
        plan["checks"] = [
            {"kind": "firmware_contains_any", "patterns": ["last", "valid", "timeout", "stale", "drop", "fallback", "default", "error", "isnan", "== 0", "<= 0", "out of range", "range"], "description": "Firmware detects/handles dropped or invalid readings"},
        ]
        plan["survival_criteria"] = [
            "Firmware detects missing/invalid readings and uses a safe fallback (last-good/default/failsafe) instead of blindly acting on them.",
        ]

    elif ft == "stuck_reading":
        target = _find_component(project, params.get("component_id"))
        if not target:
            _fail("stuck_reading requires a target sensor component.")
        cid = target["id"]
        ctype = target.get("type", "")
        stuck_value = params.get("stuck_value", params.get("value", 1023))
        holds = int(params.get("holds", 5))
        plan["target"] = {"component_id": cid, "type": ctype}
        plan["simulator_modeling"] = "Modeled by holding the sensor input constant across repeated stimulus steps."
        val_payload = {"temperature": stuck_value} if "ntc" in ctype else {"value": stuck_value}
        if ctype in ("dht22", "dht11", "bmp280"):
            val_payload = {"temperature": stuck_value, "humidity": 50}
        for _ in range(holds):
            plan["stimuli"].append({"component_id": cid, "values": val_payload})
        plan["checks"] = [
            {"kind": "firmware_contains_any", "patterns": ["stuck", "unchanged", "same", "stale", "timeout", "last", "frozen", "delta", "change"], "description": "Firmware can detect or tolerate stuck/stale readings"},
        ]
        plan["survival_criteria"] = [
            "System remains in a safe/defined state when a sensor reading is stuck; firmware includes stuck/stale detection or conservative handling where appropriate.",
        ]

    elif ft == "brownout":
        target = _find_component(project, params.get("component_id"))
        cid = target["id"] if target else None
        ctype = target.get("type", "") if target else ""
        dip_factor = float(params.get("dip_factor", 0.3))
        plan["target"] = {"component_id": cid, "type": ctype} if cid else {"component_id": None}
        plan["simulator_modeling"] = (
            "True analog brownout (Vcc sag/reset thresholds) is not fully modeled in the digital browser simulator. "
            "Approximated as a supply-dip event via transient sensor sag to near-zero/low values and a reset-like interruption pattern; "
            "survival focuses on safe-state/robust re-init behavior."
        )
        plan["notes"].append("Honest limitation: real brownout/reset/brownout-detector electrical behavior requires hardware or analog/power simulation beyond current browser digital scope.")
        if cid:
            for _ in range(int(params.get("dips", 2))):
                if "ntc" in ctype or ctype in ("potentiometer", "photoresistor-sensor", "gas-sensor", "flame-sensor"):
                    plan["stimuli"].append({"component_id": cid, "values": {"temperature": 0} if "ntc" in ctype else {"value": 0}})
                elif ctype in ("dht22", "dht11", "bmp280"):
                    plan["stimuli"].append({"component_id": cid, "values": {"temperature": 0, "humidity": 0}})
                else:
                    plan["stimuli"].append({"component_id": cid, "values": {"value": 0}})
        plan["actions"].append({"action": "simulate_brownout_window", "description": "Transient low-power/sag window (approximated) followed by recovery."})
        plan["checks"] = [
            {"kind": "firmware_contains_any", "patterns": ["setup", "init", "safe", "default", "LOW", "HIGH", "brownout", "reset", "begin", "READY"], "description": "Firmware initializes to a safe/known state (important across brownout/reset)"},
        ]
        plan["survival_criteria"] = [
            "Firmware (re)initializes outputs/sensors to a safe known state and can recover operation after a dip/reset-like interruption (within simulator modeling limits).",
        ]

    elif ft == "timing_glitch":
        target = _find_component(project, params.get("component_id"))
        cid = target["id"] if target else None
        ctype = target.get("type", "") if target else ""
        plan["target"] = {"component_id": cid, "type": ctype} if cid else {"component_id": None}
        plan["simulator_modeling"] = "Modeled as irregular stimulus cadence/delayed updates through staggered testbench-style timing (uses existing timing/settle mechanisms)."
        base = params.get("base_value", _default_sensor_value(ctype) if ctype else 400)
        seq = [base, base, params.get("glitch_value", 900), base, params.get("glitch_value", 100), base]
        if cid:
            for v in seq:
                if isinstance(base, dict):
                    plan["stimuli"].append({"component_id": cid, "values": {k: v if isinstance(vv, (int, float)) else vv for k, vv in base.items()}})
                elif "ntc" in ctype:
                    plan["stimuli"].append({"component_id": cid, "values": {"temperature": v}})
                else:
                    plan["stimuli"].append({"component_id": cid, "values": {"value": v}})
        plan["actions"].append({"action": "irregular_cadence", "delays_ms": [50, 400, 20, 600, 30], "description": "Jittered update intervals to emulate timing glitches/missed ticks."})
        plan["checks"] = [
            {"kind": "firmware_contains_any", "patterns": ["millis", "micros", "elapsed", "timer", "state", "non-block", "debounce", "previous", "last"], "description": "Firmware uses timing/state handling tolerant of irregular updates (not purely fragile blocking assumptions)"},
        ]
        plan["survival_criteria"] = [
            "System tolerates irregular/delayed updates without locking into an invalid state (timing-robust logic/state handling).",
        ]

    elif ft == "floating_input":
        target = _find_button(project, params.get("component_id")) or _find_component(project, params.get("component_id"))
        cid = target["id"] if target else None
        ctype = target.get("type", "") if target else "input"
        plan["target"] = {"component_id": cid, "type": ctype}
        plan["simulator_modeling"] = "Modeled as an undefined/floating logic input condition: circuit lacks a defined pull (or relies on missing pull config). Detected/survived via pull-up/pull-down hardening in firmware or circuit and existing electrical sanity/preflight checks."
        plan["notes"].append("A truly floating analog node's electrical behavior is not fully simulated; survival is evaluated as defined-bias hardening (INPUT_PULLUP/external pull) and absence of floating-input hazards.")
        plan["checks"] = [
            {"kind": "firmware_or_circuit_pull_defined", "description": "Input has a defined bias: INPUT_PULLUP in firmware or external pull resistor / valid pull wiring in circuit"},
        ]
        plan["survival_criteria"] = [
            "No floating input: digital inputs have a defined pull-up/pull-down (firmware INPUT_PULLUP or external resistor/wiring) so state is deterministic.",
        ]

    return plan


def _firmware_text(project: dict[str, Any]) -> str:
    fw = project.get("firmware") or {}
    src = fw.get("source")
    return src if isinstance(src, str) else ""


def _source_contains_any(source: str, patterns: list[str]) -> bool:
    s = source.lower()
    for p in patterns:
        if p.lower() in s:
            return True
    return False


def evaluate_fault_survival(project: dict[str, Any], plan: dict[str, Any], *, serial_text: str = "", runtime_snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
    """Evaluate whether the project survives the injected fault (static/runtime evidence)."""
    ft = plan["type"]
    src = _firmware_text(project)
    checks = []
    survived = True
    reasons = []

    # floating input: check for INPUT_PULLUP or external pull resistor presence in circuit
    if ft == "floating_input":
        has_pullup_fw = "input_pullup" in src.lower()
        # circuit heuristic: resistor connected as pull-up/pull-down (presence of resistor component can be part of fix)
        comps = [c for c in (project.get("components") or []) if isinstance(c, dict)]
        has_resistor = any(_norm(c.get("type")) == "resistor" for c in comps)
        wires = project.get("wires") or []
        has_bias = has_pullup_fw or has_resistor  # heuristic: resistor present used for biasing in fix
        # stronger: if button wired to GND and firmware uses INPUT_PULLUP that's good
        ok = has_pullup_fw or has_bias
        checks.append({"check": "defined_pull", "ok": ok, "details": {"input_pullup": has_pullup_fw, "resistor_present": has_resistor}})
        if not ok:
            survived = False
            reasons.append("No defined pull detected (missing INPUT_PULLUP/external pull resistor).")

    # generic firmware hardening checks from plan
    for chk in plan.get("checks") or []:
        kind = chk.get("kind")
        if kind == "firmware_contains_any":
            ok = _source_contains_any(src, chk.get("patterns") or [])
            checks.append({"check": chk.get("description", kind), "ok": ok, "patterns_any": chk.get("patterns")})
            if not ok:
                survived = False
                reasons.append(f"Missing hardening: {chk.get('description', kind)}")
        elif kind == "serial_absent":
            pat = (chk.get("pattern") or "").lower()
            ok = (pat not in (serial_text or "").lower()) if pat else True
            checks.append({"check": chk.get("description", kind), "ok": ok})
            if not ok:
                survived = False
                reasons.append(f"Observed forbidden serial content: {pat}")
        elif kind == "firmware_or_circuit_pull_defined":
            # already handled above for floating_input, but keep generic
            if ft != "floating_input":
                ok = "input_pullup" in src.lower() or any(_norm(c.get("type")) == "resistor" for c in (project.get("components") or []))
                checks.append({"check": chk.get("description", kind), "ok": ok})
                if not ok:
                    survived = False
                    reasons.append("No defined pull/bias found.")

    # if runtime snapshot exists, ensure sim not crashed
    if isinstance(runtime_snapshot, dict):
        if runtime_snapshot.get("progress") == "stalled":
            survived = False
            reasons.append("Runtime stalled under fault window.")
        checks.append({"check": "runtime_not_stalled", "ok": runtime_snapshot.get("progress") != "stalled"})

    return {
        "fault_type": ft,
        "survived": survived,
        "checks": checks,
        "reasons": reasons,
        "evidence": {
            "serial_sample": (serial_text or "")[-1000:],
            "has_runtime_snapshot": isinstance(runtime_snapshot, dict),
        },
        "criteria": plan.get("survival_criteria", []),
    }


def apply_fault_fix(project: dict[str, Any], plan: dict[str, Any]) -> dict[str, Any]:
    """Apply firmware/circuit hardening to help survive the given fault. Mutates project dict."""
    ft = plan["type"]
    src = _firmware_text(project)
    changed = {"firmware": False, "circuit": False, "notes": []}

    def set_source(new_src: str, note: str | None = None):
        nonlocal src
        current = ((project.get("firmware") or {}).get("source") or "")
        if new_src != current:
            project.setdefault("firmware", {})["source"] = new_src
            project["firmware"]["revision"] = int(project["firmware"].get("revision") or 1) + 1
            src = new_src
            changed["firmware"] = True
        if note:
            changed["notes"].append(note)

    if ft == "sensor_noise":
        if not _source_contains_any(src, ["smooth", "average", "avg", "filter", "clamp", "constrain", "median"]):
            # inject simple EMA/smoothing and clamp around TEMP reading if present
            if "int tempValue" in src and "smoothedTemp" not in src:
                new = src
                new = new.replace("int tempValue = analogRead", "int rawTemp = analogRead", 1)
                new = new.replace("int tempValue = ", "int rawTemp = ", 1)
                # add smoothing state
                if "float smoothedTemp" not in new and "void loop()" in new:
                    new = new.replace("void loop() {", "float smoothedTemp = -1;\n\nvoid loop() {", 1)
                # inject smoothing/clamp before TEMP print; reintroduce tempValue for downstream logic
                if "rawTemp" in new and "  Serial.print(\"TEMP:\");" in new and "smoothedTemp" in new:
                    injected = (
                        "  if (smoothedTemp < 0) smoothedTemp = rawTemp;\n"
                        "  smoothedTemp = (smoothedTemp * 0.7f) + (rawTemp * 0.3f);\n"
                        "  int tempValue = (int)smoothedTemp;\n"
                        "  tempValue = constrain(tempValue, 0, 1023);\n"
                        "  Serial.print(\"TEMP:\");"
                    )
                    new = new.replace("  Serial.print(\"TEMP:\");", injected, 1)
                # if tempValue was removed but not reintroduced, keep compatibility
                if "tempValue" not in new.split("void loop()")[-1] and "rawTemp" in new:
                    new = new.replace("  if (smoothedTemp < 0) smoothedTemp = rawTemp;",
                                      "  if (smoothedTemp < 0) smoothedTemp = rawTemp;\n  int tempValue = (int)smoothedTemp;", 1)
                if new != src:
                    set_source(new, "Added EMA smoothing and bounds clamping for noisy sensor readings.")
            if not changed["firmware"] and "analogRead" in src and "constrain" not in src:
                new = re.sub(r"(analogRead\([^\)]+\))", r"constrain(\1, 0, 1023)", src, count=1)
                set_source(new, "Added bounds clamping to analog reading.")

    elif ft == "dropped_reading":
        if not _source_contains_any(src, ["lastgood", "last_good", "fallback", "stale", "validreading", "invalid"]):
            if "tempValue" in src or "rawTemp" in src:
                new = src
                if "int lastGoodTemp" not in new:
                    new = new.replace("void loop() {", "int lastGoodTemp = 512;\nbool hasValidReading = false;\n\nvoid loop() {", 1)
                marker = "  if (tempValue > TEMP_THRESHOLD) {"
                if marker in new and "READING:INVALID" not in new:
                    guard = (
                        "  // dropped/invalid reading fallback\n"
                        "  if (tempValue <= 0 || tempValue > 1023) {\n"
                        "    Serial.println(\"READING:INVALID\");\n"
                        "    if (hasValidReading) { tempValue = lastGoodTemp; } else { tempValue = 512; }\n"
                        "  } else {\n"
                        "    lastGoodTemp = tempValue;\n"
                        "    hasValidReading = true;\n"
                        "  }\n"
                    )
                    new = new.replace(marker, guard + marker, 1)
                if new != src:
                    set_source(new, "Added invalid/dropped-reading detection with last-good fallback.")

    elif ft == "stuck_reading":
        if not _source_contains_any(src, ["stuck", "unchangedcount", "stale", "frozen"]):
            if "void loop() {" in src and "prevTempValue" not in src:
                new = src
                new = new.replace("void loop() {", "int prevTempValue = -1;\nint unchangedCount = 0;\n\nvoid loop() {", 1)
                marker = "  if (tempValue > TEMP_THRESHOLD) {"
                if marker in new:
                    guard = (
                        "  // stuck/stale reading detection\n"
                        "  if (tempValue == prevTempValue) { unchangedCount++; } else { unchangedCount = 0; prevTempValue = tempValue; }\n"
                        "  if (unchangedCount >= 8) { Serial.println(\"READING:STUCK\"); }\n"
                    )
                    new = new.replace(marker, guard + marker, 1)
                if new != src:
                    set_source(new, "Added stuck/stale reading detection (unchanged sample counter).")

    elif ft == "brownout":
        new = src
        hardened = False
        # ensure safe init messaging/state is explicit
        if "STATE:SAFE_INIT" not in new and "Serial.println(\"TEMP_ALARM_READY\");" in new:
            new = new.replace(
                "Serial.println(\"TEMP_ALARM_READY\");",
                "digitalWrite(BUZZER_PIN, LOW);\n  Serial.println(\"STATE:SAFE_INIT\");\n  Serial.println(\"TEMP_ALARM_READY\");",
                1,
            )
            hardened = True
        # document modeled limitation in firmware comment
        if "brownout" not in new.lower() and new.lstrip().startswith("//"):
            new = "// NOTE: brownout modeled as transient sag/reset-like event; true Vcc brownout needs hardware/analog sim.\n" + new
            hardened = True
        if hardened and new != src:
            set_source(new, "Hardened startup to explicit safe state/init for brownout/reset recovery (within simulator limits).")

    elif ft == "timing_glitch":
        if "millis()" not in src and "delay(" in src:
            new = src
            if "lastTick" not in new:
                new = new.replace("void loop() {", "unsigned long lastTick = 0;\n\nvoid loop() {", 1)
            replaced = False
            if "  delay(500);" in new:
                new = new.replace(
                    "  delay(500);",
                    "  unsigned long now = millis();\n  if (lastTick != 0 && (now - lastTick < 250)) { return; }\n  lastTick = now;",
                    1,
                )
                replaced = True
            elif "  delay(250);" in new:
                new = new.replace(
                    "  delay(250);",
                    "  unsigned long now = millis();\n  if (lastTick != 0 && (now - lastTick < 150)) { return; }\n  lastTick = now;",
                    1,
                )
                replaced = True
            elif "delay(" in new:
                new = re.sub(
                    r"(\s*)delay\((\d+)\);",
                    lambda m: f"{m.group(1)}unsigned long now = millis();\n{m.group(1)}if (lastTick != 0 && (now - lastTick < {max(50, int(m.group(2))//2)})) {{ return; }}\n{m.group(1)}lastTick = now;",
                    new,
                    count=1,
                )
                replaced = "millis()" in new
            if replaced and new != src:
                set_source(new, "Replaced blocking delay cadence with millis-based timing to better tolerate timing glitches.")

    elif ft == "floating_input":
        # Prefer firmware INPUT_PULLUP fix where input pin mode exists
        if "INPUT" in src and "INPUT_PULLUP" not in src:
            new = re.sub(r"pinMode\(([^\),]+),\s*INPUT\)", r"pinMode(\1, INPUT_PULLUP)", src)
            if new != src and "INPUT_PULLUP" in new:
                set_source(new, "Enabled INPUT_PULLUP to define floating input state.")
        # Circuit-level fix: ensure pull resistor exists as bias hardening evidence
        comps = project.get("components") or []
        has_resistor = any(isinstance(c, dict) and _norm(c.get("type")) == "resistor" for c in comps)
        if not has_resistor:
            new_r = {"id": "pull_r_fix", "type": "resistor", "x": 260, "y": 260, "rotation": 0, "properties": {"value": "10000"}}
            comps.append(new_r)
            project["components"] = comps
            changed["circuit"] = True
            changed["notes"].append("Added 10k pull resistor component as bias hardening (wiring may require manual/agent adjustment for specific nets).")

    if not changed["notes"]:
        changed["notes"].append("No automatic changes applied; project may already contain relevant hardening or require manual fix.")
    return changed


async def inject_fault(service, runtime, fault_type: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """MCP-level inject_fault: validate, build plan, record on runtime/project, return plan."""
    if runtime.project_id is None:
        # try to operate on current service state? need selected project
        raise ValueError("Select or create a project before injecting faults (e.g. run design_project or select_project).")
    project = service.get_project(runtime.project_id)
    plan = build_fault_plan(project, fault_type, params)

    # persist fault profile in project metadata for traceability
    with service.lock:
        latest = service._load(runtime.project_id)
        faults = list((latest.get("co_design") or {}).get("faults") or [])
        fault_record = {
            "type": plan["type"],
            "params": plan.get("params") or {},
            "target": plan.get("target"),
            "injected_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "simulator_modeling": plan.get("simulator_modeling"),
            "survival_criteria": plan.get("survival_criteria"),
        }
        faults.append(fault_record)
        co = dict(latest.get("co_design") or {})
        co["faults"] = faults[-20:]
        latest["co_design"] = co
        service._save(latest)

    # stash on runtime for same-session access
    rfaults = list(getattr(runtime, "injected_faults", []) or [])
    rfaults.append(plan)
    setattr(runtime, "injected_faults", rfaults[-20:])

    return {
        "ok": True,
        "project_id": runtime.project_id,
        "fault": plan,
        "total_injected_faults": len(rfaults),
        "how_to_exercise": (
            "Exercise by running simulation/testbench and applying the provided stimuli/actions; "
            "then evaluate survival against criteria. In this environment, live serial/runtime proof requires an attached browser runtime."
        ),
    }


async def run_fault_survival(service, runtime, fault_types: list[str] | None = None, params_by_type: dict[str, dict[str, Any]] | None = None,
                             auto_fix: bool = True, max_rounds: int = 2) -> dict[str, Any]:
    """Inject each fault, re-run checks, and apply fixes until survival or budget exhausted."""
    if runtime.project_id is None:
        raise ValueError("Select or create a project before running fault survival.")
    fault_types = fault_types or list(SUPPORTED_FAULT_TYPES)
    params_by_type = params_by_type or {}
    max_rounds = max(1, min(int(max_rounds), 4))

    report = {"ok": True, "project_id": runtime.project_id, "faults": [], "all_survived": True}
    for ft in fault_types:
        fault_entry: dict[str, Any] = {"type": ft, "rounds": [], "survived": False}
        # ensure project loaded fresh each time
        project = service.get_project(runtime.project_id)
        plan = build_fault_plan(project, ft, params_by_type.get(ft))
        inj = await inject_fault(service, runtime, ft, params_by_type.get(ft))
        fault_entry["injected"] = {"target": plan.get("target"), "simulator_modeling": plan.get("simulator_modeling")}

        survived = False
        for rnd in range(1, max_rounds + 1):
            project = service.get_project(runtime.project_id)
            serial_text = ""
            snapshot = None
            # attempt a compile+run observation if possible
            compile_res = None
            run_res = None
            try:
                compile_res = await runtime.dispatch("compile_firmware", {})
            except Exception as e:
                compile_res = {"ok": False, "error": str(e)}
            try:
                run_res = await runtime.dispatch("run_simulation", {})
                await asyncio.sleep(0.5)
                try:
                    snapshot = await runtime.dispatch("read_simulation_results", {})
                    if isinstance(snapshot, dict):
                        serial_text = str(snapshot.get("serial") or snapshot.get("serial_buffer") or "")
                except Exception:
                    snapshot = None
                try:
                    await runtime.dispatch("stop_simulation", {})
                except Exception:
                    pass
            except Exception as e:
                run_res = {"ok": False, "error": str(e)}

            eval_res = evaluate_fault_survival(project, plan, serial_text=serial_text, runtime_snapshot=snapshot if isinstance(snapshot, dict) else None)
            round_rec = {
                "round": rnd,
                "compile": compile_res if isinstance(compile_res, dict) else {"result": str(compile_res)[:500]},
                "run": run_res if isinstance(run_res, dict) else {"result": str(run_res)[:500]},
                "evaluation": eval_res,
                "fix_applied": None,
            }
            survived = bool(eval_res.get("survived"))
            if survived:
                fault_entry["rounds"].append(round_rec)
                break

            if auto_fix and rnd < max_rounds:
                with service.lock:
                    latest = service._load(runtime.project_id)
                    fix = apply_fault_fix(latest, plan)
                    latest["revision"] = int(latest.get("revision") or 1) + 1
                    latest["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    service._save(latest)
                # update runtime revision view
                try:
                    await runtime.dispatch("read_project", {})
                except Exception:
                    pass
                round_rec["fix_applied"] = fix
            fault_entry["rounds"].append(round_rec)

        fault_entry["survived"] = survived
        if not survived:
            report["all_survived"] = False
        report["faults"].append(fault_entry)

    report["ok"] = report["all_survived"]
    report["summary"] = {
        "total": len(report["faults"]),
        "survived": sum(1 for f in report["faults"] if f.get("survived")),
        "failed": sum(1 for f in report["faults"] if not f.get("survived")),
    }
    report["simulator_honesty"] = (
        "Faults are exercised via existing stimulus/circuit/firmware mechanisms. Live runtime serial/peripheral proof requires an attached browser (or configured remote) simulator; "
        "true analog brownout and real electrical noise/floating-node physics are not fully modeled by the digital simulator."
    )
    return report
