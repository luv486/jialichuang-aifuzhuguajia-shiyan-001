"""需求解析：自然语言 -> DesignSpec。

当前为规则解析器（零依赖、可离线、结果可解释）。
LLM 解析器后续以同一接口接入（见 backends/providers 设计），
两者输出同一 DesignSpec，下游无感知。
"""
from __future__ import annotations

import re

from .spec import DesignSpec, PowerSpec

# ---- 词表：功能 / 接口 ----
FUNCTION_WORDS: dict[str, list[str]] = {
    "timer_555": ["555", "定时器"],
    "breathing_led": ["呼吸灯", "呼吸"],
    "boost": ["升压", "boost"],
    "buck": ["降压", "稳压", "ldo", "buck", "step-down"],
    "display_oled": ["oled", "显示屏", "屏幕"],
    "bus_i2c": ["i2c", "i²c"],
    "sensor_temp_humidity": ["温湿度", "传感器", "sensor"],
    "mcu": ["单片机", "mcu", "主控", "esp32", "stm32"],
    "motor_driver": ["电机", "马达", "motor"],
    "relay": ["继电器", "relay"],
}

INTERFACE_WORDS: dict[str, list[str]] = {
    "typec": ["type-c", "typec", "type c", "usb-c"],
    "usb_a": ["usb-a", "usb a"],
    "header": ["排针", "杜邦", "端子"],
}

_V_IN = re.compile(r"(\d+(?:\.\d+)?)\s*[vV]\s*(?:输入|供电|input|进)", re.I)
_V_OUT = re.compile(r"(\d+(?:\.\d+)?)\s*[vV]\s*(?:输出|out)", re.I)
# "3.3V/500mA 稳压输出" 这类写法
_V_SLASH = re.compile(r"(\d+(?:\.\d+)?)\s*[vV]\s*/\s*(\d+(?:\.\d+)?)\s*(?:ma|mA|A)", re.I)
_V_TRANS = re.compile(r"(\d+(?:\.\d+)?)\s*[vV]?\s*转\s*(\d+(?:\.\d+)?)\s*[vV]", re.I)
_V_ANY = re.compile(r"(\d+(?:\.\d+)?)\s*[vV]\b")
_I_OUT = re.compile(r"(\d+(?:\.\d+)?)\s*(?:a|A)(?![A-Za-z0-9])")
_I_MA = re.compile(r"(\d+(?:\.\d+)?)\s*(?:ma|mA|毫安)")
_PERIOD = re.compile(r"(\d+(?:\.\d+)?)\s*(秒|s\b|ms|毫秒)")


def _find_terms(text: str, table: dict[str, list[str]]) -> list[str]:
    low = text.lower()
    hits = []
    for key, words in table.items():
        if any(w.lower() in low for w in words):
            hits.append(key)
    return hits


def _first_float(pattern: re.Pattern, text: str) -> float | None:
    m = pattern.search(text)
    return float(m.group(1)) if m else None


def parse_wish(text: str) -> DesignSpec:
    """把一句话需求解析为 DesignSpec。"""
    text = (text or "").strip()
    if not text:
        raise ValueError("需求文本为空")

    functions = _find_terms(text, FUNCTION_WORDS)
    interfaces = _find_terms(text, INTERFACE_WORDS)

    power = PowerSpec()
    # 电压：优先 "X输入 / Y输出 / A转B"
    v_in = _first_float(_V_IN, text)
    v_out = _first_float(_V_OUT, text)
    m_slash = _V_SLASH.search(text)
    if m_slash:
        v_out = float(m_slash.group(1))
    m = _V_TRANS.search(text)
    if m:
        v_in = float(m.group(1))
        v_out = float(m.group(2))
    if v_in is None and v_out is None:
        any_v = [_V_ANY.findall(text)]
        flat = any_v[0] if any_v else []
        if len(flat) == 1:
            v_in = float(flat[0])

    power.input_voltage_v = v_in
    power.output_voltage_v = v_out

    i_a = _first_float(_I_OUT, text)
    i_ma = _first_float(_I_MA, text)
    if i_ma is not None:
        power.output_current_a = i_ma / 1000.0
    elif i_a is not None:
        power.output_current_a = i_a

    low = text.lower()
    if any(w in low for w in ["锂电池", "锂电", "lipo", "18650", "聚合物电池"]):
        power.battery = True
        power.source = "battery_lipo"
    if any(w in low for w in ["type-c", "typec", "type c", "usb-c"]):
        power.source = "usb_c" if not power.battery else power.source
    if any(w in low for w in ["充电", "charge"]):
        power.charging = True
    if power.battery and power.input_voltage_v is None:
        power.input_voltage_v = 3.7
    if power.source == "usb_c" and power.input_voltage_v is None:
        power.input_voltage_v = 5.0

    # 周期
    period_ms = None
    pm = _PERIOD.search(text)
    if pm:
        val = float(pm.group(1))
        unit = pm.group(2).lower()
        period_ms = val * 1000 if unit in ("秒", "s") else val
    elif "呼吸" in text:
        period_ms = 2000.0

    # 板型判定
    board_type = "generic"
    if "timer_555" in functions and "breathing_led" in functions:
        board_type = "timer_led"
    elif "boost" in functions:
        board_type = "boost"
    elif "buck" in functions:
        board_type = "buck"
    elif "sensor_temp_humidity" in functions or "display_oled" in functions:
        board_type = "sensor_node"

    # 隐含依赖：显示屏 / I2C 外设 需要主控
    if ("display_oled" in functions or "bus_i2c" in functions) and "mcu" not in functions:
        functions.append("mcu")

    # 标题
    title = text[:28] + ("…" if len(text) > 28 else "")

    matched = len(functions) + len(interfaces) + (1 if power.input_voltage_v else 0)
    confidence = min(1.0, 0.45 + 0.12 * matched)

    return DesignSpec(
        title=title,
        raw_text=text,
        board_type=board_type,
        functions=sorted(set(functions)),
        interfaces=sorted(set(interfaces)),
        power=power,
        period_ms=period_ms,
        constraints={"max_cost_cny": None, "layers": 2, "board_size_mm": None},
        confidence=round(confidence, 2),
    )
