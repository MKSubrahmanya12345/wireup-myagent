import asyncio
import json
from pathlib import Path

import pytest
from fastapi import HTTPException

from backend.wireup.hardware.hardware import DEFAULT_SOURCE, HardwareService


PROJECT_SUBDIRS = ('wireup-files', 'android-files', 'website-files')


class RecordingCompiler:
    def __init__(self):
        self.source = None
        self.config_values = None

    async def compile(self, project, config_values):
        self.source = project['firmware']['source']
        self.config_values = config_values
        return {
            'status': 'not_compiled', 'stdout': '', 'stderr': '',
            'errors': [], 'artifact': None, 'compiled_at': 'now',
            'source': self.source, 'compile_source': self.source,
        }


def test_project_gets_id_folder_with_three_subfolders(tmp_path: Path):
    projects_root = tmp_path / 'projects'
    service = HardwareService(tmp_path / 'data', projects_root=projects_root)

    project = service.create_project('Layout', 'arduino-uno')
    root = projects_root / project['id']

    assert all((root / name).is_dir() for name in PROJECT_SUBDIRS)
    source_file = root / 'wireup-files' / 'sketch.ino'
    assert source_file.is_file()
    assert source_file.read_text(encoding='utf-8') == project['firmware']['source']


def test_legacy_folder_named_for_project_is_migrated_into_wireup_files(tmp_path: Path):
    projects_root = tmp_path / 'projects'
    legacy = projects_root / 'Serial-Hello-World'
    (legacy / 'firmware').mkdir(parents=True)
    (legacy / 'firmware' / 'sketch.ino').write_text(DEFAULT_SOURCE, encoding='utf-8')
    (legacy / 'README.md').write_text('legacy notes', encoding='utf-8')
    service = HardwareService(tmp_path / 'data', projects_root=projects_root)

    project = service.create_project('Serial Hello World', 'arduino-uno')
    files = projects_root / project['id'] / 'wireup-files'

    assert (files / 'sketch.ino').read_text(encoding='utf-8') == DEFAULT_SOURCE
    assert (files / 'README.md').read_text(encoding='utf-8') == 'legacy notes'


def test_stray_legacy_folder_is_not_copied_into_a_new_project(tmp_path: Path):
    projects_root = tmp_path / 'projects'
    legacy = projects_root / 'weather-news-esp32'
    (legacy / 'firmware').mkdir(parents=True)
    (legacy / 'firmware' / 'sketch.ino').write_text(DEFAULT_SOURCE, encoding='utf-8')
    (legacy / 'README.md').write_text('somebody else\'s notes', encoding='utf-8')
    service = HardwareService(tmp_path / 'data', projects_root=projects_root)

    project = service.create_project('A fresh idea', 'unselected')
    files = projects_root / project['id'] / 'wireup-files'

    assert all((projects_root / project['id'] / name).is_dir() for name in PROJECT_SUBDIRS)
    assert service.list_project_files(project) == []
    assert list(files.iterdir()) == []
    assert project['firmware']['source'] == ''
    assert service.get_project(project['id'])['firmware']['source'] == ''

    config = json.loads((projects_root / project['id'] / 'opencode.jsonc').read_text(encoding='utf-8'))
    assert project['id'] in config['instructions'][0]
    assert str(projects_root / project['id']) in config['instructions'][0]
    assert config['mcp']['servers']['wireup']['url'] == 'http://127.0.0.1:8000/api/mcp/http'


def test_generated_opencode_config_defines_scope_limited_v2_subagents(tmp_path: Path):
    projects_root = tmp_path / 'projects'
    service = HardwareService(tmp_path / 'data', projects_root=projects_root)
    project = service.create_project('Parallel agents', 'arduino-uno')
    config = json.loads((projects_root / project['id'] / 'opencode.jsonc').read_text(encoding='utf-8'))

    assert config['$schema'] == 'https://opencode.ai/config.json'
    assert config['default_agent'] == 'build'
    agents = config['agents']
    assert {name: agents[name]['mode'] for name in ('canvas', 'code', 'verify')} == {
        'canvas': 'subagent', 'code': 'subagent', 'verify': 'subagent',
    }
    assert agents['build']['mode'] == 'primary'
    assert {'action': 'subagent', 'resource': '*', 'effect': 'allow'} in agents['build']['permissions']
    assert any(
        rule['action'] == 'subagent' and rule['effect'] == 'allow'
        for rule in config['permissions']
    )

    def effects(name, action):
        return [rule['effect'] for rule in agents[name]['permissions'] if rule['action'] == action]

    assert 'deny' in effects('canvas', 'edit')
    assert 'deny' in effects('canvas', 'shell')
    assert 'deny' in effects('canvas', 'wireup_*')
    assert 'allow' in effects('canvas', 'wireup_add_component')
    assert not effects('canvas', 'wireup_compile_firmware')

    assert 'deny' in effects('code', 'wireup_add_component')
    assert 'deny' in effects('code', 'wireup_compile_firmware')
    code_edit_rules = [rule for rule in agents['code']['permissions'] if rule['action'] == 'edit']
    assert code_edit_rules[0]['effect'] == 'deny' and code_edit_rules[0]['resource'] == '*'
    assert {rule['resource'] for rule in code_edit_rules if rule['effect'] == 'allow'} == {
        'wireup-files/*', 'android-files/*', 'website-files/*',
    }

    assert 'deny' in effects('verify', 'edit')
    assert 'deny' in effects('verify', 'wireup_*')
    assert not effects('verify', 'wireup_add_component')
    assert 'allow' in effects('verify', 'wireup_compile_firmware')
    assert 'allow' in effects('verify', 'wireup_analyze_preflight')

    instructions = '\n'.join(config['instructions'])
    assert project['id'] in instructions
    assert str(projects_root / project['id']) in instructions
    assert 'clarifying' in instructions and 'first step' in instructions
    assert 'parallel' in instructions
    assert 'single-source-of-truth' in instructions
    assert 'Do not spawn subagents' not in instructions


def test_disk_file_is_the_firmware_source_of_truth(tmp_path: Path):
    projects_root = tmp_path / 'projects'
    service = HardwareService(tmp_path / 'data', projects_root=projects_root)
    created = service.create_project('Disk source', 'arduino-uno')
    source_file = projects_root / created['id'] / 'wireup-files' / 'sketch.ino'
    updated = 'void setup() { Serial.begin(115200); }\nvoid loop() {}\n'
    source_file.write_text(updated, encoding='utf-8')

    loaded = service.get_project(created['id'])

    assert loaded['firmware']['source'] == updated
    assert loaded['firmware']['revision'] == created['firmware']['revision'] + 1


def test_compile_uses_the_file_in_wireup_files(tmp_path: Path):
    projects_root = tmp_path / 'projects'
    compiler = RecordingCompiler()
    service = HardwareService(tmp_path / 'data', projects_root=projects_root, compiler=compiler)
    created = service.create_project('Compile file', 'arduino-uno')
    source_file = projects_root / created['id'] / 'wireup-files' / 'sketch.ino'
    updated = 'void setup() { pinMode(13, OUTPUT); }\nvoid loop() {}\n'
    source_file.write_text(updated, encoding='utf-8')

    asyncio.run(service.command(created['id'], 'compile_firmware'))

    assert compiler.source == updated


def test_file_api_lists_reads_writes_and_deletes_with_revision_check(tmp_path: Path):
    service = HardwareService(tmp_path / 'data', projects_root=tmp_path / 'projects')
    created = service.create_project('File API', 'arduino-uno')

    assert service.list_project_files(created) == ['sketch.ino']
    assert service.read_project_file(created, 'sketch.ino') == created['firmware']['source']

    updated = service.write_project_file(created['id'], 'notes.txt', 'hello', created['revision'])
    assert service.read_project_file(created, 'notes.txt') == 'hello'
    assert service.list_project_files(created) == ['notes.txt', 'sketch.ino']

    with pytest.raises(HTTPException) as conflict:
        service.write_project_file(created['id'], 'notes.txt', 'stale', created['revision'] - 1)
    assert conflict.value.status_code == 409

    service.delete_project_file(created['id'], 'notes.txt', updated['revision'])
    assert service.list_project_files(created) == ['sketch.ino']
    with pytest.raises(HTTPException) as canonical:
        service.delete_project_file(created['id'], 'sketch.ino', updated['revision'])
    assert canonical.value.status_code == 409


def test_project_file_paths_cannot_escape_wireup_files(tmp_path: Path):
    service = HardwareService(tmp_path / 'data', projects_root=tmp_path / 'projects')
    created = service.create_project('Path guard', 'arduino-uno')
    files = tmp_path / 'projects' / created['id'] / 'wireup-files'
    (tmp_path / 'outside.txt').write_text('not a project file', encoding='utf-8')
    (files / 'link.txt').symlink_to(tmp_path / 'outside.txt')

    with pytest.raises(HTTPException) as traversal:
        service.read_project_file(created, '../outside.txt')
    assert traversal.value.status_code == 400
    with pytest.raises(HTTPException) as symlink:
        service.read_project_file(created, 'link.txt')
    assert symlink.value.status_code == 400
    assert 'link.txt' not in service.list_project_files(created)


def test_set_firmware_makes_the_open_file_canonical_and_compile_stays_transient(tmp_path: Path):
    compiler = RecordingCompiler()
    service = HardwareService(tmp_path / 'data', projects_root=tmp_path / 'projects', compiler=compiler)
    created = service.create_project('Selected source', 'arduino-uno')
    source = (
        'static const char *WIFI_SSID = "sketch-ssid";\n'
        'static const char *WIFI_PASSWORD = "sketch-secret";\n'
        'void setup() {}\nvoid loop() {}\n'
    )

    saved = service.write_project_file(
        created['id'], 'weather.ino', source, created['revision'], set_firmware=True,
    )
    assert saved['firmware']['filename'] == 'weather.ino'
    assert saved['firmware']['source'] == source
    assert (tmp_path / 'projects' / created['id'] / 'wireup-files' / 'weather.ino').read_text(encoding='utf-8') == source

    result = asyncio.run(service.command(created['id'], 'compile_firmware', {
        'source_path': 'weather.ino',
        'config_values': {'wifi-password': 'submitted-secret'},
    }))

    assert compiler.source == source
    assert compiler.config_values == {'wifi-password': 'submitted-secret'}
    assert 'submitted-secret' not in result['source']
    mirror = (tmp_path / 'data' / f"{created['id']}.json").read_text(encoding='utf-8')
    assert 'submitted-secret' not in mirror
    assert 'sketch-secret' in json.loads(mirror)['firmware']['source']
