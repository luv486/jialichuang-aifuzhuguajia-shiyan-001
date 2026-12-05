"""EDA 后端适配层。

- MockBackend：离线可跑，产出结构化的模拟制造文件，用于测试与演示链路。
- LcedaBackend：驱动嘉立创EDA专业版内置 CLI。启动前先探测安装路径与版本，
  版本不足直接给出可执行的修复建议，不做静默降级。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .spec import DesignSpec

MIN_CLI_VERSION = (4, 1, 70)
RECOMMENDED_VERSION = (4, 1, 118)

CANDIDATE_EXES = [
    r"D:/PCBruanjian/lceda-pro/lceda-pro.exe",
    r"C:/Program Files/LCEDA Pro/lceda-pro.exe",
    r"C:/Program Files/easyeda-pro/easyeda-pro.exe",
    os.path.expandvars(r"%LOCALAPPDATA%/Programs/lceda-pro/lceda-pro.exe"),
]


class BackendError(RuntimeError):
    """后端不可用或调用失败。"""


class MockBackend:
    """离线后端：不依赖 EDA 客户端，产出可校验的结构化文件。"""

    name = "mock"

    def available(self) -> tuple[bool, str]:
        return True, "mock 后端始终可用（离线模拟，不生成真实 Gerber）"

    def generate(self, spec: DesignSpec, bom: list[dict[str, Any]], out_dir: Path) -> dict[str, Any]:
        out_dir.mkdir(parents=True, exist_ok=True)
        mfg = out_dir / "manufacturing"
        mfg.mkdir(exist_ok=True)

        netlist = ["# 模拟网表（mock 后端，仅用于链路验证）", f"# project: {spec.title}"]
        for item in bom:
            netlist.append(f"COMP {item['ref']} {item['value']} {item['package']}")
        netlist.append("NET VCC U1.8 C1.1")
        netlist.append("NET GND U1.1 C1.2")
        (mfg / "netlist.net").write_text("\n".join(netlist) + "\n", encoding="utf-8")

        layers = ["F_Cu", "B_Cu", "F_Mask", "B_Mask", "F_Silkscreen", "Edge_Cuts"]
        for layer in layers:
            (mfg / f"{layer}.gbr").write_text(f"# simulated {layer}\n", encoding="utf-8")

        (mfg / "drill.txt").write_text("# simulated drill\n", encoding="utf-8")
        (mfg / "pick_and_place.csv").write_text(
            "ref,value,package,x_mm,y_mm\n" + "\n".join(
                f"{b['ref']},{b['value']},{b['package']},0,0" for b in bom
            ) + "\n", encoding="utf-8")

        svg = self._board_svg(spec, len(bom))
        (out_dir / "board_preview.svg").write_text(svg, encoding="utf-8")

        return {
            "backend": "mock",
            "simulated": True,
            "netlist": str(mfg / "netlist.net"),
            "gerber_dir": str(mfg),
            "gerber_layers": layers,
            "board_preview": str(out_dir / "board_preview.svg"),
            "note": "mock 后端产物仅用于验证数据链路，不可直接投产。",
        }

    @staticmethod
    def _board_svg(spec: DesignSpec, parts: int) -> str:
        w, h = 90, 60
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="360" height="240" '
            f'viewBox="0 0 {w} {h}">'
            f'<rect x="2" y="2" width="{w-4}" height="{h-4}" rx="3" '
            f'fill="#0b6b3a" stroke="#f5c542" stroke-width="0.8"/>'
            f'<text x="{w/2}" y="8" font-size="3" fill="#fff" text-anchor="middle">'
            f'{spec.board_type}</text>'
            f'<text x="{w/2}" y="{h-6}" font-size="2.4" fill="#d9f2e3" text-anchor="middle">'
            f'{parts} parts · simulated layout</text>'
            '</svg>'
        )


class LcedaBackend:
    """嘉立创EDA专业版 CLI 后端。"""

    name = "lceda"

    def __init__(self, exe: str | None = None):
        self.exe = exe or self._locate()

    @staticmethod
    def _locate() -> str | None:
        env = os.environ.get("LCEDA_PRO_EXE")
        if env and Path(env).exists():
            return env
        for cand in CANDIDATE_EXES:
            if cand and Path(cand).exists():
                return cand
        which = shutil.which("lceda-pro") or shutil.which("easyeda-pro")
        return which

    def probe(self) -> dict[str, Any]:
        """探测安装路径与版本，返回结构化结果。"""
        if not self.exe:
            return {"found": False, "exe": None, "version": None,
                    "reason": "未找到 lceda-pro.exe，可用环境变量 LCEDA_PRO_EXE 指定"}
        version = None
        raw = ""
        for flag in ("--version", "-v"):
            try:
                p = subprocess.run([self.exe, flag], capture_output=True, text=True, timeout=20)
                raw = (p.stdout or "") + (p.stderr or "")
                m = re.search(r"(\d+)\.(\d+)\.(\d+)", raw)
                if m:
                    version = tuple(int(x) for x in m.groups())
                    break
            except (OSError, subprocess.SubprocessError):
                continue
        ok = bool(version) and version >= MIN_CLI_VERSION
        return {
            "found": True,
            "exe": self.exe,
            "version": ".".join(map(str, version)) if version else None,
            "min_required": ".".join(map(str, MIN_CLI_VERSION)),
            "recommended": ".".join(map(str, RECOMMENDED_VERSION)),
            "cli_ready": ok,
            "raw": raw.strip()[:200],
        }

    def available(self) -> tuple[bool, str]:
        info = self.probe()
        if not info["found"]:
            return False, info["reason"]
        if not info["cli_ready"]:
            return False, (
                f"客户端版本 {info['version']} 低于 CLI 要求 {info['min_required']}；"
                f"请升级到 {info['recommended']} 或更高"
            )
        return True, f"EDA CLI 就绪：{info['version']}"

    def help_text(self) -> str:
        """以本机 --help 为准发现命令，不依赖记忆中的接口。"""
        if not self.exe:
            raise BackendError("未找到 EDA 可执行文件")
        try:
            p = subprocess.run([self.exe, "--help"], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            raise BackendError(f"调用 --help 失败：{exc}") from exc
        return (p.stdout or "") + (p.stderr or "")

    def generate(self, spec: DesignSpec, bom: list[dict[str, Any]], out_dir: Path) -> dict[str, Any]:
        ok, msg = self.available()
        if not ok:
            raise BackendError(msg)
        raise BackendError(
            "CLI 已就绪，但工程生成命令需按本机 --help 实际发现后接入；"
            "当前版本请先运行 `python -m wish2hw.backends --help-dump` 查看可用命令"
        )


if __name__ == "__main__":  # 手工探测入口
    info = LcedaBackend().probe()
    print(json.dumps(info, ensure_ascii=False, indent=2))
