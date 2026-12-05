"""设计意图数据模型。

所有下游环节（选型、校验、生成）都只依赖这里的结构，不直接读自然语言，
这样换模型/换解析器不影响主链路。
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any


@dataclass
class PowerSpec:
    """供电与功耗约束。"""
    input_voltage_v: float | None = None
    output_voltage_v: float | None = None
    output_current_a: float | None = None
    source: str = "unknown"          # usb_c | battery_lipo | dc_jack | unknown
    battery: bool = False
    charging: bool = False
    rails: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DesignSpec:
    """一句话需求的结构化结果。"""
    title: str
    raw_text: str
    board_type: str = "generic"      # timer_led | boost | buck | sensor_node
    functions: list[str] = field(default_factory=list)
    interfaces: list[str] = field(default_factory=list)
    power: PowerSpec = field(default_factory=PowerSpec)
    period_ms: float | None = None
    constraints: dict[str, Any] = field(default_factory=dict)
    unknown_terms: list[str] = field(default_factory=list)
    confidence: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["power"] = self.power.to_dict()
        return d

    @property
    def has(self):
        def _has(name: str) -> bool:
            return name in self.functions or name in self.interfaces
        return _has
