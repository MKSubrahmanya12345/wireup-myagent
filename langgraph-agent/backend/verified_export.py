"""Verified export for co-designed WireUp projects (step 4).

Produces, when checks pass (or as honestly reported), the artifacts a user needs
before touching hardware:
  - wiring diagram (SVG)
  - bill of materials (CSV: part, quantity, value, supplier link if possible)
  - final firmware
  - short verification report of which tests and faults passed

This module extends existing WireUp services (preflight/BOM, circuit validation,
compiler state, co-design/fault metadata) and does not add a simulator. Reports
are explicit about simulator limits and what still requires a real-board check.
"""

from __future__ import annotations

import copy
import csv
import io
import math
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

from backend.wireup.hardware.circuit_wiring import _validate as validate_circuit_state
from backend.wireup.hardware.hardware import COMPONENT_PINS, BOARD_CONFIG
from backend.wireup.hardware.preflight import BOARD_PROFILES, _canonical_type, analyze_preflight, generate_bom_report

_SIMULATOR_LIMITS = [
    "Digital runtime observations only: no analog voltage/current, slew, setup/hold, or real electrical-noise proof.",
    "GPIO timelines (when captured) come from a bounded retained edge-sample ring; dropped samples are not interpolated.",
    "UART text timeline is ordered console text, not guaranteed bit/baud-timed framing unless sampled pins provide sufficient fidelity.",
    "I2C/SPI views are grouped pin timelines; byte/frame protocol decoding is not guaranteed by the digital sample stream.",
    "True analog brownout (Vcc sag/reset thresholds) and real floating-node/electrical-noise physics are not fully modeled.",
    "A passing simulation or static check is not a substitute for bench validation on real hardware.",
]

_REAL_BOARD_CHECKLIST = [
    "Inspect wiring/polarity and verify no rail short with a meter before first power-up.",
    "Confirm supply current/thermal margins and regulator limits under real load (including motor/servo surges).",
    "Validate timing, noise immunity, sensor calibration, and edge cases on the physical board.",
    "Re-test safety-relevant behavior (fault handling, brownout/reset recovery, stuck sensors) on hardware.",
]


def _xml_escape(text: Any) -> str:
    s = str(text if text is not None else "")
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def _component_display_name(comp: dict[str, Any], catalog: Any = None) -> str:
    ctype = _canonical_type(comp.get("type", ""))
    cid = comp.get("id", ctype)
    if cid == "board" or ctype in BOARD_PROFILES:
        return BOARD_PROFILES.get(ctype, {}).get("name") or ctype
    if catalog and hasattr(catalog, "components"):
        entry = catalog.components.get(ctype) or {}
        name = entry.get("name")
        if name:
            return str(name)
    return ctype.replace("-", " ").title() or cid


def _pin_local_positions(comp: dict[str, Any], catalog: Any = None) -> dict[str, tuple[float, float]]:
    """Return component-local pin coordinates {pin_name: (x,y)} when known."""
    ctype = _canonical_type(comp.get("type", ""))
    # Prefer extracted component pin catalog (element-local coordinates)
    record = COMPONENT_PINS.get(ctype)
    if record and isinstance(record.get("pins"), list):
        out: dict[str, tuple[float, float]] = {}
        for pin in record["pins"]:
            if isinstance(pin, dict) and isinstance(pin.get("name"), str):
                out[pin["name"]] = (float(pin.get("x", 0)), float(pin.get("y", 0)))
        if out:
            return out
    # Fallback: catalog pinInfo
    if catalog and hasattr(catalog, "components"):
        entry = catalog.components.get(ctype) or {}
        for pin in entry.get("pinInfo") or []:
            if isinstance(pin, dict) and isinstance(pin.get("name"), str):
                # avoid overwriting; first pass collect
                pass
        info = entry.get("pinInfo") or []
        if isinstance(info, list) and info:
            out = {}
            for pin in info:
                if isinstance(pin, dict) and isinstance(pin.get("name"), str):
                    out[pin["name"]] = (float(pin.get("x", 0)), float(pin.get("y", 0)))
            if out:
                return out
    return {}


def _rotate_point(x: float, y: float, cx: float, cy: float, degrees: float) -> tuple[float, float]:
    rad = math.radians(degrees or 0.0)
    c, s = math.cos(rad), math.sin(rad)
    dx, dy = x - cx, y - cy
    return (cx + dx * c - dy * s, cy + dx * s + dy * c)


def _component_geometry(comp: dict[str, Any], catalog: Any = None) -> dict[str, Any]:
    """Compute drawing geometry and world-space pin anchors for a component."""
    cid = comp.get("id", "part")
    ctype = _canonical_type(comp.get("type", ""))
    x = float(comp.get("x", 0) or 0)
    y = float(comp.get("y", 0) or 0)
    rot = float(comp.get("rotation", 0) or 0)
    local_pins = _pin_local_positions(comp, catalog)

    if local_pins:
        xs = [p[0] for p in local_pins.values()]
        ys = [p[1] for p in local_pins.values()]
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)
        pad = 10.0
        w = max(60.0, (max_x - min_x) + pad * 2)
        h = max(36.0, (max_y - min_y) + pad * 2)
        # local box origin relative to pin local coords
        box_ox, box_oy = min_x - pad, min_y - pad
        cx_local, cy_local = box_ox + w / 2.0, box_oy + h / 2.0
    else:
        # estimate from catalog pins list
        pin_names = []
        if catalog and hasattr(catalog, "components"):
            pin_names = list((catalog.components.get(ctype) or {}).get("pins") or [])
        w = 120.0 if ctype in BOARD_PROFILES or cid == "board" else 90.0
        h = max(44.0, 28.0 + 12.0 * max(1, len(pin_names)))
        box_ox, box_oy = 0.0, 0.0
        cx_local, cy_local = w / 2.0, h / 2.0
        # distribute pins around left/right edges
        for i, name in enumerate(pin_names):
            side = 0 if i % 2 == 0 else 1
            row = i // 2
            px = 0.0 if side == 0 else w
            py = 18.0 + row * 14.0
            local_pins[str(name)] = (px, min(py, h - 8.0))

    # world-space anchor for pin: rotate local point around local box center, then translate by component origin
    pin_world: dict[str, tuple[float, float]] = {}
    for name, (px, py) in local_pins.items():
        rx, ry = _rotate_point(px, py, cx_local, cy_local, rot)
        pin_world[name] = (x + rx, y + ry)

    # component box corners in world space (for drawing rotated rect as polygon)
    corners_local = [
        (box_ox, box_oy),
        (box_ox + w, box_oy),
        (box_ox + w, box_oy + h),
        (box_ox, box_oy + h),
    ]
    corners_world = [(_rotate_point(px, py, cx_local, cy_local, rot)[0] + x,
                      _rotate_point(px, py, cx_local, cy_local, rot)[1] + y) for px, py in corners_local]
    center_world = (x + cx_local, y + cy_local)

    return {
        "id": cid,
        "type": ctype,
        "x": x,
        "y": y,
        "rotation": rot,
        "w": w,
        "h": h,
        "center": center_world,
        "corners": corners_world,
        "pins_local": local_pins,
        "pins_world": pin_world,
    }


def generate_wiring_diagram_svg(project: dict[str, Any], catalog: Any = None) -> dict[str, Any]:
    """Generate a deterministic wiring/placement diagram as SVG."""
    components = [c for c in (project.get("components") or []) if isinstance(c, dict) and c.get("id")]
    wires = [w for w in (project.get("wires") or []) if isinstance(w, dict)]

    geoms = [_component_geometry(c, catalog) for c in components]
    by_id = {g["id"]: g for g in geoms}

    # Bounds
    points: list[tuple[float, float]] = []
    for g in geoms:
        points.extend(g["corners"])
        points.extend(g["pins_world"].values())
    for w in wires:
        for wp in (w.get("waypoints") or []):
            if isinstance(wp, dict):
                try:
                    points.append((float(wp.get("x", 0)), float(wp.get("y", 0))))
                except Exception:
                    pass
    if not points:
        points = [(0, 0), (400, 240)]
    min_x = min(p[0] for p in points) - 60
    min_y = min(p[1] for p in points) - 60
    max_x = max(p[0] for p in points) + 60
    max_y = max(p[1] for p in points) + 60
    width = max(320.0, max_x - min_x)
    height = max(220.0, max_y - min_y)

    # Wire routes
    def endpoint_world(endpoint: Any) -> tuple[float, float] | None:
        if not isinstance(endpoint, dict):
            return None
        cid, pin = endpoint.get("component"), endpoint.get("pin")
        g = by_id.get(cid)
        if not g:
            return None
        if isinstance(pin, str) and pin in g["pins_world"]:
            return g["pins_world"][pin]
        # fallback to component center
        return g["center"]

    wire_lines = []
    for w in wires:
        start = endpoint_world(w.get("from"))
        end = endpoint_world(w.get("to"))
        if not start or not end:
            continue
        pts = [start]
        for wp in (w.get("waypoints") or []):
            if isinstance(wp, dict):
                try:
                    pts.append((float(wp["x"]), float(wp["y"])))
                except Exception:
                    continue
        pts.append(end)
        color = str(w.get("color") or "#3b82f6")
        if not re.fullmatch(r"#[0-9a-fA-F]{6}|[a-zA-Z]{1,20}", color):
            color = "#3b82f6"
        wire_lines.append({
            "id": w.get("id"),
            "points": pts,
            "color": color,
            "from": w.get("from"),
            "to": w.get("to"),
        })

    lines: list[str] = []
    lines.append(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{min_x:.2f} {min_y:.2f} {width:.2f} {height:.2f}" width="{int(width)}" height="{int(height)}">')
    title = _xml_escape(project.get("name") or project.get("id") or "WireUp Project")
    lines.append(f'  <title>{title} - Wiring Diagram</title>')
    lines.append('  <defs><style>')
    lines.append('    .comp{fill:#f8fafc;stroke:#334155;stroke-width:1.2;} .comp-board{fill:#eef2ff;stroke:#3730a3;}')
    lines.append('    .label{font:11px sans-serif;fill:#0f172a;} .sublabel{font:9px sans-serif;fill:#334155;}')
    lines.append('    .pin{font:8px monospace;fill:#475569;} .wire{fill:none;stroke-width:2.2;stroke-linecap:round;stroke-linejoin:round;}')
    lines.append('    .endpoint{fill:#ffffff;stroke:#0f172a;stroke-width:1;}')
    lines.append('  </style></defs>')
    lines.append(f'  <rect x="{min_x:.2f}" y="{min_y:.2f}" width="{width:.2f}" height="{height:.2f}" fill="#ffffff"/>')
    lines.append('  <g id="wires">')
    for wl in wire_lines:
        pts_str = " ".join(f"{px:.2f},{py:.2f}" for px, py in wl["points"])
        frm = wl.get("from") or {}
        to = wl.get("to") or {}
        label = f'{frm.get("component","?")}:{frm.get("pin","?")} -> {to.get("component","?")}:{to.get("pin","?")}'
        lines.append(f'    <polyline class="wire" points="{pts_str}" stroke="{_xml_escape(wl["color"])}"><title>{_xml_escape(label)}</title></polyline>')
        sx, sy = wl["points"][0]
        ex, ey = wl["points"][-1]
        lines.append(f'    <circle class="endpoint" cx="{sx:.2f}" cy="{sy:.2f}" r="2.8"/>')
        lines.append(f'    <circle class="endpoint" cx="{ex:.2f}" cy="{ey:.2f}" r="2.8"/>')
    lines.append('  </g>')

    lines.append('  <g id="components">')
    for g in geoms:
        comp_obj = next((c for c in components if c.get("id") == g["id"]), {"id": g["id"], "type": g["type"]})
        display = _component_display_name(comp_obj, catalog)
        cls = "comp comp-board" if (g["id"] == "board" or g["type"] in BOARD_PROFILES) else "comp"
        pts_str = " ".join(f"{px:.2f},{py:.2f}" for px, py in g["corners"])
        lines.append(f'    <g data-id="{_xml_escape(g["id"])}" data-type="{_xml_escape(g["type"])}">')
        lines.append(f'      <polygon class="{cls}" points="{pts_str}"/>')
        cx, cy = g["center"]
        # place labels near top of box (approx using first corner)
        lx, ly = g["corners"][0][0] + 6, g["corners"][0][1] + 14
        lines.append(f'      <text class="label" x="{lx:.2f}" y="{ly:.2f}">{_xml_escape(g["id"])}</text>')
        lines.append(f'      <text class="sublabel" x="{lx:.2f}" y="{ly + 12:.2f}">{_xml_escape(display[:40])}</text>')
        # draw a few pin markers/labels (cap to avoid clutter)
        for idx, (pname, (px, py)) in enumerate(sorted(g["pins_world"].items())):
            lines.append(f'      <circle cx="{px:.2f}" cy="{py:.2f}" r="2.2" fill="#334155"/>')
            if idx < 24:  # label subset for readability
                ox = 4.0 if px >= cx else -4.0
                anchor = "start" if ox > 0 else "end"
                lines.append(f'      <text class="pin" x="{px + ox:.2f}" y="{py - 3:.2f}" text-anchor="{anchor}">{_xml_escape(pname)}</text>')
        lines.append('    </g>')
    lines.append('  </g>')

    lines.append('  <g id="legend">')
    lines.append(f'    <text class="sublabel" x="{min_x + 8:.2f}" y="{max_y - 10:.2f}">Wiring/placement diagram generated from project state (component positions, pin mappings, and wire routes). Verify against real parts/pinouts before assembly.</text>')
    lines.append('  </g>')
    lines.append('</svg>')

    svg = "\n".join(lines)
    return {
        "format": "svg",
        "filename": f"wiring-diagram-{project.get('id','project')}.svg",
        "content": svg,
        "component_count": len(components),
        "wire_count": len(wire_lines),
        "notes": [
            "SVG wiring/placement diagram derived from stored component coordinates, pin mappings, and wire routes/waypoints.",
            "Pin coordinates are based on available catalog/component pin maps; where exact pin geometry is unavailable, anchors are approximated.",
            "Use this as an assembly aid and verify physical pinouts/orientation against datasheets and the actual parts before powering hardware.",
        ],
    }


def _supplier_search_link(part: str, value: str, ctype: str) -> str:
    query = " ".join(x for x in [part, value if value and value != "Standard" else "", ctype.replace("-", " ")] if x).strip()
    if not query:
        return ""
    # Generic supplier search link (best-effort, "if possible")
    return f"https://www.digikey.com/en/products/result?keywords={quote_plus(query)}"


def generate_bom_csv(project: dict[str, Any], catalog: Any = None) -> dict[str, Any]:
    """Generate BOM with required CSV columns: part, quantity, value, supplier link if possible."""
    report = generate_bom_report(project, catalog)
    items = report.get("items") or []

    rows = []
    for item in items:
        part = str(item.get("part") or item.get("type") or "")
        qty = int(item.get("quantity") or 0)
        value = str(item.get("value") or "")
        ctype = str(item.get("type") or "")
        link = _supplier_search_link(part, value, ctype)
        rows.append({
            "part": part,
            "quantity": qty,
            "value": value,
            "supplier_link": link,
            # extra helpful fields (kept in report payload, CSV sticks to required columns)
            "designators": " ".join(item.get("designators") or []),
            "component_ids": list(item.get("component_ids") or []),
            "type": ctype,
        })

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=["part", "quantity", "value", "supplier_link"])
    writer.writeheader()
    for r in rows:
        writer.writerow({k: r[k] for k in ("part", "quantity", "value", "supplier_link")})

    return {
        "filename": f"bom-{project.get('id','project')}.csv",
        "content": buf.getvalue(),
        "rows": rows,
        "total_line_items": len(rows),
        "total_parts": sum(r["quantity"] for r in rows),
        "notes": [
            "Supplier links are best-effort search URLs when a specific distributor part number is not known; verify exact part numbers/ratings before ordering.",
        ],
    }


def _safe_get(d: Any, *keys: str, default: Any = None) -> Any:
    cur = d
    for k in keys:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(k)
    return cur if cur is not None else default


def _compiler_evidence(project: dict[str, Any]) -> dict[str, Any]:
    comp = project.get("compiler") or {}
    status = comp.get("status")
    errors = comp.get("errors") or []
    artifact = comp.get("artifact") or {}
    has_artifact = isinstance(artifact, dict) and bool(artifact.get("id") or artifact.get("hex") or artifact.get("bin"))
    ok = status in ("simulation_ready", "compilation_complete") and not errors and not comp.get("stale", False)
    return {
        "status": status or "not_compiled",
        "ok": bool(ok),
        "stale": bool(comp.get("stale", False)),
        "errors": errors[:10] if isinstance(errors, list) else errors,
        "compiled_at": comp.get("compiled_at"),
        "artifact": {
            "id": artifact.get("id"),
            "format": artifact.get("format"),
            "board": artifact.get("board"),
            "source_revision": artifact.get("source_revision"),
            "project_revision": artifact.get("project_revision"),
            "url": artifact.get("url"),
            "size_bytes": artifact.get("size_bytes"),
        } if isinstance(artifact, dict) else None,
        "has_artifact": has_artifact,
    }


def _fault_evidence(project: dict[str, Any]) -> dict[str, Any]:
    co = project.get("co_design") or {}
    injected = co.get("faults") if isinstance(co, dict) else None
    injected = injected if isinstance(injected, list) else []
    # recorded pass/fail results are not persisted by current fault_injection flow; report honestly
    results = co.get("fault_results") if isinstance(co, dict) else None
    results = results if isinstance(results, list) else []
    passed = [r for r in results if isinstance(r, dict) and r.get("survived") is True]
    failed = [r for r in results if isinstance(r, dict) and r.get("survived") is False]
    known_outcomes = len(passed) + len(failed)
    return {
        "injected_count": len(injected),
        "injected": injected,
        "recorded_results": results,
        "passed_count": len(passed),
        "failed_count": len(failed),
        "all_recorded_passed": (known_outcomes > 0 and len(failed) == 0),
        "evidence_complete": known_outcomes == len(injected) and known_outcomes > 0,
    }


def _test_evidence(project: dict[str, Any]) -> dict[str, Any]:
    co = project.get("co_design") or {}
    tests = co.get("tests") or co.get("test_results") or co.get("testbench_results")
    if isinstance(tests, dict):
        tests_list = [tests]
    elif isinstance(tests, list):
        tests_list = tests
    else:
        tests_list = []
    passed = [t for t in tests_list if isinstance(t, dict) and (t.get("ok") is True or t.get("passed") is True or t.get("status") == "pass")]
    failed = [t for t in tests_list if isinstance(t, dict) and (t.get("ok") is False or t.get("passed") is False or t.get("status") == "fail")]
    return {
        "recorded_count": len(tests_list),
        "passed_count": len(passed),
        "failed_count": len(failed),
        "all_recorded_passed": (len(tests_list) > 0 and len(failed) == 0),
        "records": tests_list,
    }


def _firmware_export(project: dict[str, Any]) -> dict[str, Any]:
    fw = project.get("firmware") or {}
    source = fw.get("source") if isinstance(fw.get("source"), str) else ""
    filename = fw.get("filename") or "firmware.txt"
    board = project.get("board")
    if filename == "sketch.ino" and board and str(board).startswith("raspberry-pi-"):
        filename = "main.py"
    return {
        "filename": filename,
        "source": source,
        "revision": fw.get("revision"),
        "size_bytes": len(source.encode("utf-8")),
        "board": board,
    }


def build_verification_report(service: Any, project: dict[str, Any], *, catalog: Any = None) -> dict[str, Any]:
    """Assemble verification evidence and honest pass/fail status for export."""
    catalog = catalog or getattr(service, "catalog", None)
    preflight = analyze_preflight(project)
    try:
        validation = validate_circuit_state(service, project)
    except Exception as e:
        validation = {"valid": False, "errors": [{"code": "validation_error", "message": str(e)}], "warnings": [], "scope": None}
    compiler = _compiler_evidence(project)
    faults = _fault_evidence(project)
    tests = _test_evidence(project)
    firmware = _firmware_export(project)

    preflight_ok = preflight.get("verdict") == "pass"
    preflight_no_errors = int((preflight.get("summary") or {}).get("errors") or 0) == 0
    validation_ok = bool(validation.get("valid"))
    has_firmware = bool(firmware.get("source", "").strip())

    # "verified" means: no blocking static/electrical errors in available checks and firmware present.
    # Compile/fault/test runtime proof may be unavailable in some environments; reported explicitly.
    checks = {
        "firmware_present": has_firmware,
        "circuit_validation_pass": validation_ok,
        "preflight_pass": preflight_ok,
        "preflight_no_errors": preflight_no_errors,
        "compile_ok_current": compiler["ok"],
        "tests_all_recorded_passed": tests["all_recorded_passed"] if tests["recorded_count"] else None,
        "faults_all_recorded_passed": faults["all_recorded_passed"] if faults["evidence_complete"] else None,
    }
    blocking_failures = []
    if not has_firmware:
        blocking_failures.append("No firmware source present.")
    if not validation_ok:
        blocking_failures.append("Circuit validation reported errors.")
    if not preflight_no_errors:
        blocking_failures.append("Pre-flight electrical DRC reported errors.")
    if tests["failed_count"]:
        blocking_failures.append("Recorded tests include failures.")
    if faults["failed_count"]:
        blocking_failures.append("Recorded fault-survival results include failures.")

    # conservative verified flag: no known blocking failures; note if runtime proofs missing
    verified = len(blocking_failures) == 0
    runtime_proof_gaps = []
    if not compiler["ok"]:
        runtime_proof_gaps.append("No current successful compile artifact recorded (compile may be stale, missing, or not run in this session).")
    if tests["recorded_count"] == 0:
        runtime_proof_gaps.append("No structured test/testbench pass records stored in project evidence.")
    if faults["evidence_complete"]:
        pass
    elif faults["injected_count"] == 0:
        runtime_proof_gaps.append("No fault-injection campaign results recorded.")
    else:
        runtime_proof_gaps.append("Injected faults recorded but per-fault pass/fail survival results are not fully stored; re-run run_fault_survival for recorded evidence.")

    report = {
        "project_id": project.get("id"),
        "project_name": project.get("name"),
        "board": project.get("board"),
        "revision": project.get("revision"),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "verified": verified,
        "status": "pass" if verified and not runtime_proof_gaps else ("pass_with_gaps" if verified else "fail"),
        "checks": checks,
        "blocking_failures": blocking_failures,
        "runtime_proof_gaps": runtime_proof_gaps,
        "preflight": {
            "verdict": preflight.get("verdict"),
            "summary": preflight.get("summary"),
            "rails": preflight.get("rails"),
            "findings": preflight.get("findings"),
        },
        "circuit_validation": {
            "valid": validation.get("valid"),
            "errors": validation.get("errors", []),
            "warnings": validation.get("warnings", []),
            "scope": validation.get("scope"),
        },
        "compiler": compiler,
        "tests": tests,
        "faults": faults,
        "firmware": {k: firmware[k] for k in ("filename", "revision", "size_bytes", "board")},
        "simulator_limits": _SIMULATOR_LIMITS,
        "real_board_checks_required": _REAL_BOARD_CHECKLIST,
    }

    # Short human-readable report
    short_lines = []
    short_lines.append(f"Project: {report['project_name'] or report['project_id']} ({report['board']}) rev {report['revision']}")
    short_lines.append(f"Status: {report['status'].upper()} (verified={report['verified']})")
    short_lines.append(f"- Circuit validation: {'PASS' if validation_ok else 'FAIL'} ({len(validation.get('errors') or [])} errors, {len(validation.get('warnings') or [])} warnings)")
    pf = preflight.get("summary") or {}
    short_lines.append(f"- Pre-flight DRC: {str(preflight.get('verdict','?')).upper()} ({pf.get('errors',0)} errors, {pf.get('warnings',0)} warnings)")
    short_lines.append(f"- Compile: {'PASS' if compiler['ok'] else 'NOT PROVEN'} (status={compiler['status']}, stale={compiler['stale']}, artifact={compiler['has_artifact']})")
    if tests["recorded_count"]:
        short_lines.append(f"- Tests recorded: {tests['passed_count']}/{tests['recorded_count']} passed, {tests['failed_count']} failed")
    else:
        short_lines.append("- Tests recorded: none stored")
    if faults["evidence_complete"]:
        short_lines.append(f"- Fault survival (recorded): {faults['passed_count']}/{faults['injected_count']} survived, {faults['failed_count']} failed")
    elif faults["injected_count"]:
        short_lines.append(f"- Faults injected: {faults['injected_count']} (survival pass/fail not fully recorded)")
    else:
        short_lines.append("- Faults: no injection campaign recorded")
    if blocking_failures:
        short_lines.append("Blocking failures: " + "; ".join(blocking_failures))
    if runtime_proof_gaps:
        short_lines.append("Evidence gaps: " + " | ".join(runtime_proof_gaps))
    short_lines.append("Simulator limits: digital/runtime-model checks only; not analog/noise/brownout-physics proof. Real-board verification still required.")
    report["short_report"] = "\n".join(short_lines)

    return report


def export_verified_project(service: Any, project_id: str) -> dict[str, Any]:
    """Generate wiring diagram, BOM CSV, firmware, and verification report."""
    with service.lock:
        project = copy.deepcopy(service._load(project_id))
    catalog = getattr(service, "catalog", None)

    wiring = generate_wiring_diagram_svg(project, catalog)
    bom = generate_bom_csv(project, catalog)
    firmware = _firmware_export(project)
    report = build_verification_report(service, project, catalog=catalog)

    export = {
        "project_id": project.get("id"),
        "project_name": project.get("name"),
        "board": project.get("board"),
        "revision": project.get("revision"),
        "generated_at": report["generated_at"],
        "verified": report["verified"],
        "status": report["status"],
        "wiring_diagram": wiring,
        "bom": bom,
        "firmware": firmware,
        "report": report,
        "artifacts": [
            {"kind": "wiring_diagram", "format": "svg", "filename": wiring["filename"], "content": wiring["content"]},
            {"kind": "bom", "format": "csv", "filename": bom["filename"], "content": bom["content"]},
            {"kind": "firmware", "format": "text", "filename": firmware["filename"], "content": firmware["source"]},
            {"kind": "report", "format": "markdown", "filename": f"verification-report-{project.get('id','project')}.md", "content": report["short_report"] + "\n"},
            {"kind": "report", "format": "json", "filename": f"verification-report-{project.get('id','project')}.json", "content": None},
        ],
        "notes": [
            "Export generated from current project state and available verification evidence.",
            "If status is not a full pass, resolve blocking failures and/or collect missing runtime proof before relying on this as hardware-ready.",
        ] + _SIMULATOR_LIMITS[:3],
    }
    return export
