"""wish2hw — 许愿式硬件开发 Agent.

自然语言需求 -> 结构化设计意图 -> 选型/BOM -> 规则校验 -> EDA 工程生成。

设计原则：
- 零第三方依赖，纯标准库，评委可直接 `python tests/run_cases.py` 复现。
- 后端可插拔：mock 后端离线可跑；lceda 后端驱动嘉立创EDA专业版 CLI。
"""
from .spec import DesignSpec, PowerSpec
from .parser import parse_wish
from .design import make_plan, build_bom
from .verify import run_checks
from .backends import MockBackend, LcedaBackend, BackendError

__all__ = [
    "DesignSpec",
    "PowerSpec",
    "parse_wish",
    "make_plan",
    "build_bom",
    "run_checks",
    "MockBackend",
    "LcedaBackend",
    "BackendError",
]

__version__ = "0.1.0"
