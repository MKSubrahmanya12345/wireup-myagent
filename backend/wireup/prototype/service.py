from __future__ import annotations

import hashlib
import json
import uuid
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select

from backend.wireup.core.database import AsyncSessionLocal
from backend.wireup.core.db_models import PhysicalPrototype, PrototypeRun
from backend.wireup.hardware.hardware import service as hw_service


TEMPLATES: list[dict[str, Any]] = [
    {
        'id': 'generic',
        'name': 'Generic Prototype',
        'description': 'A blank physical prototype. Map electrical signals to actuators, sensors, and bodies manually.',
        'category': 'generic',
        'slots': [],
    },
    {
        'id': 'rc-car',
        'name': 'RC Car / Rover',
        'description': 'Two drive motors, steering or differential drive, optional distance sensor and camera mount.',
        'category': 'robotics',
        'slots': [
            {'id': 'left_motor', 'type': 'actuator', 'required': True, 'description': 'Left drive motor or motor driver input'},
            {'id': 'right_motor', 'type': 'actuator', 'required': True, 'description': 'Right drive motor or motor driver input'},
            {'id': 'steering', 'type': 'actuator', 'required': False, 'description': 'Optional steering servo'},
            {'id': 'distance_sensor', 'type': 'sensor', 'required': False, 'description': 'Front distance/obstacle sensor'},
            {'id': 'imu', 'type': 'sensor', 'required': False, 'description': 'Optional IMU/orientation sensor'},
        ],
    },
    {
        'id': 'robot-arm',
        'name': 'Robotic Arm',
        'description': 'Multi-joint arm with servo/stepper actuators and optional end-effector sensor.',
        'category': 'robotics',
        'slots': [
            {'id': 'joint_1', 'type': 'actuator', 'required': True, 'description': 'Base joint'},
            {'id': 'joint_2', 'type': 'actuator', 'required': False, 'description': 'Shoulder/elbow joint'},
            {'id': 'joint_3', 'type': 'actuator', 'required': False, 'description': 'Wrist/end-effector joint'},
            {'id': 'end_effector', 'type': 'actuator', 'required': False, 'description': 'Gripper or tool actuator'},
        ],
    },
    {
        'id': 'pan-tilt',
        'name': 'Pan-Tilt System',
        'description': 'Two-axis pan/tilt mount for cameras, sensors, or small payloads.',
        'category': 'robotics',
        'slots': [
            {'id': 'pan', 'type': 'actuator', 'required': True, 'description': 'Pan servo/motor'},
            {'id': 'tilt', 'type': 'actuator', 'required': True, 'description': 'Tilt servo/motor'},
            {'id': 'sensor', 'type': 'sensor', 'required': False, 'description': 'Mounted sensor payload'},
        ],
    },
    {
        'id': 'smart-device',
        'name': 'Smart Device / IoT Enclosure',
        'description': 'Static or lightly interactive device with indicators, sensors, and networked control.',
        'category': 'iot',
        'slots': [
            {'id': 'indicator', 'type': 'actuator', 'required': False, 'description': 'LED/display/buzzer output'},
            {'id': 'sensor', 'type': 'sensor', 'required': False, 'description': 'Environment/input sensor'},
            {'id': 'network', 'type': 'controller', 'required': False, 'description': 'WiFi/BLE/serial control channel'},
        ],
    },
]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


async def _project_snapshot(project_id: str, user_id: str | None = None) -> dict[str, Any]:
    project = None
    try:
        project = hw_service.get_project(project_id)
    except Exception:
        project = None
    if project is None:
        try:
            project = await hw_service._load_from_db(project_id, user_id)
        except Exception:
            project = None
    if project is None:
        # Fallback: read directly from DB project table
        try:
            from backend.wireup.core.db_models import Project as DBProject
            async with AsyncSessionLocal() as db:
                row = await db.get(DBProject, project_id)
                if row and (not user_id or str(row.user_id) == str(user_id)):
                    data = dict(row.data or {})
                    project = {
                        'id': row.id, 'name': row.name, 'board': row.board, 'revision': row.revision,
                        'components': data.get('components', []), 'wires': data.get('wires', []),
                        'firmware': data.get('firmware', {}), 'compiler': data.get('compiler'),
                        '_user_id': str(row.user_id),
                    }
        except Exception:
            project = None
    if project is None:
        raise HTTPException(status_code=404, detail=f'Project not found: {project_id}')
    if user_id and str(project.get('_user_id') or '') and str(project.get('_user_id')) != str(user_id):
        raise HTTPException(status_code=404, detail='Project not found on this account.')
    return project


def _infer_signals(project: dict[str, Any]) -> list[dict[str, Any]]:
    signals: list[dict[str, Any]] = []
    components = project.get('components') or []
    wires = project.get('wires') or []

    by_id = {c.get('id'): c for c in components if isinstance(c, dict)}
    for wire in wires:
        if not isinstance(wire, dict):
            continue
        frm = wire.get('from') or {}
        to = wire.get('to') or {}
        for endpoint, other in ((frm, to), (to, frm)):
            comp = by_id.get(endpoint.get('component'))
            if not isinstance(comp, dict):
                continue
            ctype = str(comp.get('type') or '')
            pin = str(endpoint.get('pin') or '')
            cid = str(comp.get('id') or '')
            if not cid or not pin:
                continue
            lower = pin.lower()
            sig_type = 'digital'
            direction = 'output'
            if 'pwm' in lower or pin.upper().startswith('D'):
                sig_type = 'pwm' if any(k in lower for k in ('pwm', 'ena', 'enb', 'enable', 'servo')) else 'digital'
            if any(k in lower for k in ('adc', 'a0', 'a1', 'a2', 'a3', 'a4', 'a5', 'analog')):
                sig_type = 'analog'
                direction = 'input'
            if any(k in ctype for k in ('servo', 'motor', 'relay', 'buzzer', 'led', 'rgb', 'fan', 'pump')):
                direction = 'output'
            if any(k in ctype for k in ('sensor', 'button', 'switch', 'pot', 'joystick', 'pir', 'photo', 'ntc', 'gas', 'flame', 'sound', 'ir', 'keypad', 'encoder')):
                direction = 'input'
            name = f'{cid}.{pin}'
            if any(s['name'] == name for s in signals):
                continue
            signals.append({
                'name': name,
                'direction': direction,
                'signal_type': sig_type,
                'component_id': cid,
                'pin': pin,
                'notes': f'Inferred from {ctype} via wire to {other.get("component")}.{other.get("pin")}',
            })
    signals.sort(key=lambda s: s['name'])
    return signals[:200]


def _infer_control_interfaces(project: dict[str, Any], manifest_signals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    components = project.get('components') or []
    text = ' '.join([str(c.get('type', '')).lower() + ' ' + str(c.get('id', '')).lower() for c in components if isinstance(c, dict)])
    interfaces = []
    if any(k in text for k in ['esp32', 'esp8266', 'wifi', 'wroom', 'wrover']):
        interfaces.append({'type': 'wifi', 'protocol': 'http/websocket/mqtt', 'notes': 'WiFi-capable board detected; expose control endpoints or bridge through adapter.'})
    if any(k in text for k in ['ble', 'bluetooth', 'hc-05', 'hc-06']):
        interfaces.append({'type': 'bluetooth', 'protocol': 'serial/ble', 'notes': 'Bluetooth-capable component detected.'})
    interfaces.append({'type': 'serial', 'protocol': 'usb-serial', 'notes': 'Default serial control/debug channel.'})
    if any(s.get('signal_type') in ('i2c','spi') for s in manifest_signals):
        interfaces.append({'type': 'bus', 'protocol': 'i2c/spi', 'notes': 'Bus signals detected; map to physical sensors/actuators as needed.'})
    return interfaces


async def build_manifest(project_id: str, user_id: str | None = None) -> dict[str, Any]:
    project = await _project_snapshot(project_id, user_id)
    firmware = project.get('firmware') or {}
    source = str(firmware.get('source') or '')
    firmware_hash = hashlib.sha256(source.encode('utf-8')).hexdigest() if source else None
    signals = _infer_signals(project)
    manifest = {
        'version': 1,
        'project_id': project.get('id'),
        'project_name': project.get('name'),
        'project_revision': project.get('revision', 1),
        'board': project.get('board'),
        'firmware': {
            'filename': firmware.get('filename'),
            'revision': firmware.get('revision', 1),
            'hash': firmware_hash,
            'has_source': bool(source.strip()),
        },
        'components': _jsonable(project.get('components') or []),
        'wires': _jsonable(project.get('wires') or []),
        'signals': signals,
        'control_interfaces': _infer_control_interfaces(project, signals),
        'mechanical_requirements': [],
        'test_intents': [],
        'exported_at': utc_now().isoformat(),
    }
    return manifest


def suggest_mappings(manifest: dict[str, Any], template: str) -> list[dict[str, Any]]:
    signals = manifest.get('signals') or []
    slots = []
    for t in TEMPLATES:
        if t['id'] == template:
            slots = [s['id'] for s in t.get('slots', [])]
            break
    mappings = []
    used = set()
    def pick(pred, target, target_type='actuator'):
        for s in signals:
            name = str(s.get('name',''))
            if name in used: 
                continue
            blob = ' '.join([name.lower(), str(s.get('component_id','')).lower(), str(s.get('pin','')).lower(), str(s.get('notes','')).lower()])
            if pred(blob):
                used.add(name)
                mappings.append({'signal': name, 'target': target, 'target_type': target_type, 'transform': {}, 'notes': 'Suggested by WireUp prototype planner'})
                return
    if template == 'rc-car':
        pick(lambda b: any(k in b for k in ['left','l298','ena','in1','motor_a']), 'left_motor', 'actuator')
        pick(lambda b: any(k in b for k in ['right','enb','in3','motor_b']), 'right_motor', 'actuator')
        pick(lambda b: 'servo' in b or 'steer' in b, 'steering', 'actuator')
        pick(lambda b: any(k in b for k in ['ultrasonic','distance','hc-sr04','ir']), 'distance_sensor', 'sensor')
        pick(lambda b: any(k in b for k in ['imu','mpu','gyro','accel']), 'imu', 'sensor')
    elif template == 'robot-arm':
        for i,slot in enumerate([s for s in slots if s.startswith('joint') or s=='end_effector']):
            pick(lambda b, i=i: 'servo' in b or 'step' in b or 'motor' in b, slot, 'actuator')
    elif template == 'pan-tilt':
        pick(lambda b: 'pan' in b or 'servo' in b, 'pan', 'actuator')
        pick(lambda b: 'tilt' in b or 'servo' in b, 'tilt', 'actuator')
    # generic fallback: map first few outputs to actuators, inputs to sensors
    for s in signals:
        name=str(s.get('name'))
        if name in used: continue
        if str(s.get('direction')) == 'output' and len([m for m in mappings if m['target_type']=='actuator']) < 4:
            used.add(name); mappings.append({'signal':name,'target':f"actuator_{len([m for m in mappings if m['target_type']=='actuator'])+1}",'target_type':'actuator','transform':{},'notes':'Suggested generic output mapping'})
        elif str(s.get('direction')) == 'input' and len([m for m in mappings if m['target_type']=='sensor']) < 4:
            used.add(name); mappings.append({'signal':name,'target':f"sensor_{len([m for m in mappings if m['target_type']=='sensor'])+1}",'target_type':'sensor','transform':{},'notes':'Suggested generic input mapping'})
    return mappings


def list_templates() -> list[dict[str, Any]]:
    return deepcopy(TEMPLATES)


def _record_to_dict(row: PhysicalPrototype) -> dict[str, Any]:
    return {
        'id': row.id,
        'project_id': row.project_id,
        'user_id': str(row.user_id),
        'name': row.name,
        'template': row.template,
        'status': row.status,
        'manifest': _jsonable(row.manifest or {}),
        'mappings': _jsonable(row.mappings or []),
        'scene': _jsonable(row.scene or {}),
        'adapter': _jsonable(row.adapter or {}),
        'metadata': _jsonable(row.metadata_ or {}),
        'created_at': row.created_at.isoformat() if row.created_at else None,
        'updated_at': row.updated_at.isoformat() if row.updated_at else None,
    }


def _run_to_dict(row: PrototypeRun) -> dict[str, Any]:
    return {
        'id': row.id,
        'prototype_id': row.prototype_id,
        'status': row.status,
        'scenario': _jsonable(row.scenario or {}),
        'inputs': _jsonable(row.inputs or {}),
        'observations': _jsonable(row.observations or {}),
        'assertions': _jsonable(row.assertions or []),
        'logs': _jsonable(row.logs or []),
        'created_at': row.created_at.isoformat() if row.created_at else None,
        'updated_at': row.updated_at.isoformat() if row.updated_at else None,
    }


async def list_prototypes(user_id: str, project_id: str | None = None) -> list[dict[str, Any]]:
    async with AsyncSessionLocal() as db:
        stmt = select(PhysicalPrototype).where(PhysicalPrototype.user_id == uuid.UUID(user_id))
        if project_id:
            stmt = stmt.where(PhysicalPrototype.project_id == project_id)
        stmt = stmt.order_by(PhysicalPrototype.updated_at.desc())
        rows = (await db.execute(stmt)).scalars().all()
        return [_record_to_dict(r) for r in rows]


async def get_prototype(prototype_id: str, user_id: str) -> dict[str, Any]:
    async with AsyncSessionLocal() as db:
        row = await db.get(PhysicalPrototype, prototype_id)
        if not row or str(row.user_id) != str(user_id):
            raise HTTPException(status_code=404, detail='Prototype not found.')
        return _record_to_dict(row)


async def create_prototype(project_id: str, user_id: str, name: str | None = None, template: str = 'generic') -> dict[str, Any]:
    manifest = await build_manifest(project_id, user_id)
    project = await _project_snapshot(project_id, user_id)
    template_ids = {t['id'] for t in TEMPLATES}
    if template not in template_ids:
        raise HTTPException(status_code=400, detail=f'Unknown template: {template}')
    suggested = suggest_mappings(manifest, template)
    scene_objects = []
    for slot in next((t.get('slots', []) for t in TEMPLATES if t['id'] == template), []):
        scene_objects.append({'slot': slot.get('id'), 'type': slot.get('type'), 'required': slot.get('required', False), 'description': slot.get('description')})
    row = PhysicalPrototype(
        id=uuid.uuid4().hex,
        project_id=project_id,
        user_id=uuid.UUID(user_id),
        name=name or f"{project.get('name') or 'Prototype'} Physics",
        template=template,
        status='draft',
        manifest=_jsonable(manifest),
        mappings=_jsonable(suggested),
        scene={
            'template': template,
            'units': 'm',
            'objects': scene_objects,
            'environment': {'gravity': [0, -9.81, 0], 'ground': 'plane'},
            'control': {'wifi': any(i.get('type') == 'wifi' for i in manifest.get('control_interfaces', [])), 'android_app_ready': True},
        },
        adapter=validate_adapter({'type': 'mock', 'config': {}, 'available': ['mock', 'webots-mcp', 'gazebo-mcp', 'custom-mcp', 'http-bridge']}),
        metadata_={'created_from_revision': project.get('revision', 1), 'suggested_mappings': True, 'schema_version': 1},
    )
    async with AsyncSessionLocal() as db:
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return _record_to_dict(row)


async def update_prototype(prototype_id: str, user_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    async with AsyncSessionLocal() as db:
        row = await db.get(PhysicalPrototype, prototype_id)
        if not row or str(row.user_id) != str(user_id):
            raise HTTPException(status_code=404, detail='Prototype not found.')
        if 'name' in patch and patch['name'] is not None:
            row.name = str(patch['name'])[:200]
        if 'template' in patch and patch['template'] is not None:
            template = str(patch['template'])
            if template not in {t['id'] for t in TEMPLATES}:
                raise HTTPException(status_code=400, detail=f'Unknown template: {template}')
            row.template = template
        if 'status' in patch and patch['status'] is not None:
            row.status = str(patch['status'])[:32]
        if 'mappings' in patch and patch['mappings'] is not None:
            row.mappings = _jsonable(patch['mappings'])
        if 'scene' in patch and patch['scene'] is not None:
            row.scene = _jsonable(patch['scene'])
        if 'adapter' in patch and patch['adapter'] is not None:
            row.adapter = _jsonable(validate_adapter(patch['adapter']))
        if 'metadata' in patch and patch['metadata'] is not None:
            row.metadata_ = _jsonable(patch['metadata'])
        if 'test_intents' in patch and patch['test_intents'] is not None:
            manifest = deepcopy(row.manifest or {})
            manifest['test_intents'] = _jsonable(patch['test_intents'])
            row.manifest = manifest
        row.updated_at = utc_now()
        await db.commit()
        await db.refresh(row)
        return _record_to_dict(row)


async def refresh_manifest(prototype_id: str, user_id: str) -> dict[str, Any]:
    async with AsyncSessionLocal() as db:
        row = await db.get(PhysicalPrototype, prototype_id)
        if not row or str(row.user_id) != str(user_id):
            raise HTTPException(status_code=404, detail='Prototype not found.')
        row.manifest = _jsonable(await build_manifest(row.project_id, user_id))
        row.updated_at = utc_now()
        await db.commit()
        await db.refresh(row)
        return _record_to_dict(row)


async def suggest_mappings_for_prototype(prototype_id: str, user_id: str) -> dict[str, Any]:
    proto = await get_prototype(prototype_id, user_id)
    mappings = suggest_mappings(proto.get('manifest') or {}, proto.get('template') or 'generic')
    return {'prototype_id': prototype_id, 'mappings': mappings}


async def delete_prototype(prototype_id: str, user_id: str) -> dict[str, Any]:
    async with AsyncSessionLocal() as db:
        row = await db.get(PhysicalPrototype, prototype_id)
        if not row or str(row.user_id) != str(user_id):
            raise HTTPException(status_code=404, detail='Prototype not found.')
        await db.delete(row)
        await db.commit()
        return {'ok': True, 'deleted': prototype_id}


def validate_adapter(adapter: dict[str, Any] | None) -> dict[str, Any]:
    adapter = dict(adapter or {})
    adapter_type = str(adapter.get('type') or 'mock').strip() or 'mock'
    allowed = {'mock', 'webots-mcp', 'gazebo-mcp', 'custom-mcp', 'http-bridge', 'velxio-mcp'}
    if adapter_type not in allowed:
        raise HTTPException(status_code=400, detail=f'Unsupported adapter type: {adapter_type}')
    config = adapter.get('config')
    if config is None:
        config = {}
    if not isinstance(config, dict):
        raise HTTPException(status_code=400, detail='adapter.config must be an object.')
    if adapter_type in {'webots-mcp', 'gazebo-mcp', 'custom-mcp', 'http-bridge'}:
        endpoint = str(config.get('endpoint') or '').strip()
        if endpoint and not (endpoint.startswith('http://') or endpoint.startswith('https://') or endpoint.startswith('ws://') or endpoint.startswith('wss://')):
            raise HTTPException(status_code=400, detail='adapter.config.endpoint must start with http(s):// or ws(s)://')
    return {'type': adapter_type, 'config': config, 'available': adapter.get('available') or ['mock', 'webots-mcp', 'gazebo-mcp', 'velxio-mcp', 'custom-mcp', 'http-bridge']}


async def create_run(prototype_id: str, user_id: str, scenario: dict[str, Any], inputs: dict[str, Any], assertions: list[dict[str, Any]], adapter_override: dict[str, Any] | None = None) -> dict[str, Any]:
    proto = await get_prototype(prototype_id, user_id)
    adapter = validate_adapter(adapter_override or proto.get('adapter') or {})
    adapter_type = str(adapter.get('type') or 'mock')
    logs = [{'ts': utc_now().isoformat(), 'level': 'info', 'message': f'Run created with adapter={adapter_type}'}]
    observations: dict[str, Any] = {}
    status = 'created'

    if adapter_type == 'mock':
        mapped = proto.get('mappings') or []
        signals = (proto.get('manifest') or {}).get('signals') or []
        observations = {
            'adapter': 'mock',
            'template': proto.get('template'),
            'mapped_signals': len(mapped),
            'available_signals': len(signals),
            'inputs_echo': _jsonable(inputs),
            'telemetry': {
                'time_s': float(scenario.get('duration_s', 1.0)),
                'pose': {'x': 0.0, 'y': 0.0, 'z': 0.0, 'yaw': 0.0},
                'events': [],
                'notes': 'Mock adapter executed. Configure a real physics adapter for physical simulation.',
            },
        }
        results = []
        passed_all = True
        for a in assertions:
            ok = True
            if isinstance(a, dict) and 'equals' in a and 'path' in a:
                cur: Any = observations
                for part in str(a['path']).split('.'):
                    if isinstance(cur, dict):
                        cur = cur.get(part)
                    else:
                        cur = None
                        break
                ok = cur == a['equals']
            results.append({'assertion': a, 'passed': ok})
            passed_all = passed_all and ok
        observations['assertion_results'] = results
        status = 'passed' if passed_all else 'failed'
        logs.append({'ts': utc_now().isoformat(), 'level': 'info', 'message': f'Mock run completed: {status}'})
    else:
        status = 'pending_bridge'
        observations = {
            'adapter': adapter_type,
            'state': 'pending_bridge',
            'message': 'External physics adapter run prepared. Use the bridge contract to execute in Webots/Gazebo/Velxio/custom runtime and report results.',
            'bridge_contract': {
                'prototype_id': prototype_id,
                'project_id': proto.get('project_id'),
                'manifest': proto.get('manifest'),
                'mappings': proto.get('mappings'),
                'scene': proto.get('scene'),
                'adapter': adapter,
                'scenario': _jsonable(scenario),
                'inputs': _jsonable(inputs),
                'assertions': _jsonable(assertions),
                'expected_callback': {
                    'method': 'POST',
                    'path': '/api/prototypes/{prototype_id}/runs/{run_id}/complete',
                    'body': {'status': 'passed|failed|error|stopped', 'observations': {}, 'logs': []},
                },
            },
        }
        logs.append({'ts': utc_now().isoformat(), 'level': 'info', 'message': 'External adapter bridge contract generated.'})

    async with AsyncSessionLocal() as db:
        row = PrototypeRun(
            id=uuid.uuid4().hex,
            prototype_id=prototype_id,
            status=status,
            scenario=_jsonable(scenario),
            inputs=_jsonable(inputs),
            observations=_jsonable(observations),
            assertions=_jsonable(assertions),
            logs=_jsonable(logs),
        )
        db.add(row)
        proto_row = await db.get(PhysicalPrototype, prototype_id)
        if proto_row and str(proto_row.user_id) == str(user_id):
            proto_row.status = 'ready' if status in ('passed', 'failed', 'pending_bridge') else proto_row.status
            proto_row.updated_at = utc_now()
        await db.commit()
        await db.refresh(row)
        return _run_to_dict(row)


async def complete_run(prototype_id: str, run_id: str, user_id: str, status: str, observations: dict[str, Any], logs: list[dict[str, Any]]) -> dict[str, Any]:
    await get_prototype(prototype_id, user_id)
    allowed = {'passed', 'failed', 'error', 'stopped'}
    if status not in allowed:
        raise HTTPException(status_code=400, detail=f'Invalid run status: {status}')
    async with AsyncSessionLocal() as db:
        row = await db.get(PrototypeRun, run_id)
        if not row or row.prototype_id != prototype_id:
            raise HTTPException(status_code=404, detail='Prototype run not found.')
        row.status = status
        existing_obs = dict(row.observations or {})
        existing_obs.update(_jsonable(observations or {}))
        row.observations = existing_obs
        existing_logs = list(row.logs or [])
        existing_logs.extend(_jsonable(logs or []))
        existing_logs.append({'ts': utc_now().isoformat(), 'level': 'info', 'message': f'Run completed externally with status={status}'})
        row.logs = existing_logs
        row.updated_at = utc_now()
        proto_row = await db.get(PhysicalPrototype, prototype_id)
        if proto_row and str(proto_row.user_id) == str(user_id):
            proto_row.status = 'ready' if status in ('passed', 'failed', 'stopped') else 'error'
            proto_row.updated_at = utc_now()
        await db.commit()
        await db.refresh(row)
        return _run_to_dict(row)


async def list_runs(prototype_id: str, user_id: str) -> list[dict[str, Any]]:
    await get_prototype(prototype_id, user_id)
    async with AsyncSessionLocal() as db:
        stmt = select(PrototypeRun).where(PrototypeRun.prototype_id == prototype_id).order_by(PrototypeRun.created_at.desc())
        rows = (await db.execute(stmt)).scalars().all()
        return [_run_to_dict(r) for r in rows]
