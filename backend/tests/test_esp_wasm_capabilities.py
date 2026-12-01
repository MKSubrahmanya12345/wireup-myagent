import asyncio
import pytest
from fastapi import HTTPException
from backend.wireup.hardware.hardware import HardwareService, BOARD_CONFIG


def test_only_official_supported_chips_are_enabled():
    for board in ('esp32-c3','esp32-s3'):
        assert BOARD_CONFIG[board]['simulation']=='browser'
        assert BOARD_CONFIG[board]['runtime']=='esp-emu-wasm'
    for board in ('esp32-devkit-v1','esp32-devkit-c-v4'):
        assert BOARD_CONFIG[board]['simulation'] in ('remote', 'unavailable')


@pytest.mark.parametrize('board',['esp32-c3','esp32-s3'])
def test_wasm_targets_require_actual_compilation_before_run(tmp_path,board):
    service=HardwareService(tmp_path)
    project=service.create_project(board=board)
    with pytest.raises(HTTPException) as error:
        asyncio.run(service.command(project['id'],'run_simulation',runtime_token=project['runtime_token']))
    assert error.value.status_code==409
