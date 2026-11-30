from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class PrototypeSignal(BaseModel):
    model_config = ConfigDict(extra='forbid')

    name: str = Field(min_length=1, max_length=120)
    direction: Literal['input', 'output', 'bidirectional'] = 'output'
    signal_type: Literal['digital', 'pwm', 'analog', 'serial', 'i2c', 'spi', 'custom'] = 'digital'
    component_id: str | None = Field(default=None, max_length=80)
    pin: str | None = Field(default=None, max_length=80)
    notes: str | None = Field(default=None, max_length=500)


class PrototypeMapping(BaseModel):
    model_config = ConfigDict(extra='forbid')

    signal: str = Field(min_length=1, max_length=120)
    target: str = Field(min_length=1, max_length=120)
    target_type: Literal['actuator', 'sensor', 'body', 'controller', 'custom'] = 'actuator'
    transform: dict[str, Any] = Field(default_factory=dict)
    notes: str | None = Field(default=None, max_length=500)


class PrototypeManifest(BaseModel):
    model_config = ConfigDict(extra='allow')

    version: int = 1
    project_id: str
    project_revision: int = 1
    board: str | None = None
    firmware: dict[str, Any] = Field(default_factory=dict)
    components: list[dict[str, Any]] = Field(default_factory=list)
    wires: list[dict[str, Any]] = Field(default_factory=list)
    signals: list[PrototypeSignal] = Field(default_factory=list)
    mechanical_requirements: list[dict[str, Any]] = Field(default_factory=list)
    test_intents: list[dict[str, Any]] = Field(default_factory=list)


class PrototypeCreateRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    project_id: str = Field(min_length=1, max_length=64)
    name: str | None = Field(default=None, max_length=200)
    template: str = Field(default='generic', max_length=80)


class PrototypeUpdateRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    name: str | None = Field(default=None, max_length=200)
    template: str | None = Field(default=None, max_length=80)
    status: str | None = Field(default=None, max_length=32)
    mappings: list[PrototypeMapping] | None = None
    scene: dict[str, Any] | None = None
    adapter: dict[str, Any] | None = None
    metadata: dict[str, Any] | None = None
    test_intents: list[dict[str, Any]] | None = None


class PrototypeRunRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    scenario: dict[str, Any] = Field(default_factory=dict)
    inputs: dict[str, Any] = Field(default_factory=dict)
    assertions: list[dict[str, Any]] = Field(default_factory=list)
    adapter_override: dict[str, Any] | None = None


class PrototypeRunCompleteRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    status: Literal['passed', 'failed', 'error', 'stopped'] = 'passed'
    observations: dict[str, Any] = Field(default_factory=dict)
    logs: list[dict[str, Any]] = Field(default_factory=list)


class PrototypeRecord(BaseModel):
    id: str
    project_id: str
    user_id: str
    name: str
    template: str
    status: str
    manifest: dict[str, Any]
    mappings: list[dict[str, Any]]
    scene: dict[str, Any]
    adapter: dict[str, Any]
    metadata: dict[str, Any]
    created_at: datetime | None = None
    updated_at: datetime | None = None


class PrototypeRunRecord(BaseModel):
    id: str
    prototype_id: str
    status: str
    scenario: dict[str, Any]
    inputs: dict[str, Any]
    observations: dict[str, Any]
    assertions: list[dict[str, Any]]
    logs: list[dict[str, Any]]
    created_at: datetime | None = None
    updated_at: datetime | None = None
