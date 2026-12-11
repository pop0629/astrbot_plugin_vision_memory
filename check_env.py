#!/usr/bin/env python3
"""
vision_memory 环境自检。

在 AstrBot 根目录跑：
    cd /AstrBot && python3 check_env.py

只会读，不会改任何东西。
"""

import os
import sys

OK = "✅"
BAD = "❌"
WARN = "⚠️ "

results = []


def say(mark, msg):
    print(f"{mark} {msg}")
    results.append((mark, msg))


def section(t):
    print(f"\n=== {t} ===")


section("1. Python 与 AstrBot")

say(OK if sys.version_info >= (3, 10) else BAD, f"Python {sys.version.split()[0]}")

try:
    import astrbot  # noqa: F401
    say(OK, f"astrbot 可导入：{getattr(astrbot, '__file__', '?')}")
except Exception as e:
    say(BAD, f"astrbot 导入失败：{e}")


section("2. 消息部件类名（关键）")

try:
    from astrbot.core.agent import message as m

    names = [n for n in dir(m) if not n.startswith("_")]
    parts = [n for n in names if "Part" in n or "Segment" in n]
    say(OK, f"可用部件：{parts}")

    has_text = any(n in parts for n in ("TextPart", "InputTextPart"))
    has_img = any(n in parts for n in ("ImageURLPart", "ImagePart"))
    say(OK if has_text else BAD, f"TextPart 存在：{has_text}")
    say(OK if has_img else BAD, f"ImageURLPart 存在：{has_img}")

    for n in ("ImageURLPart", "TextPart"):
        cls = getattr(m, n, None)
        if cls is None:
            continue
        try:
            ins = cls()
            attrs = [a for a in ("type", "text", "image_url", "url") if hasattr(ins, a)]
            say(OK, f"{n} 实例属性：{attrs}")
            if n == "ImageURLPart" and hasattr(ins, "image_url"):
                say(OK, f"  image_url 默认值：{ins.image_url!r}")
        except Exception as e:
            say(WARN, f"{n} 无法无参实例化：{e}")
except Exception as e:
    say(BAD, f"导入 message 模块失败：{e}")


section("3. filter 与钩子")

try:
    from astrbot.api.event import filter

    for attr in ("on_llm_request", "event_message_type", "command", "llm_tool"):
        has = hasattr(filter.filter, attr) if hasattr(filter, "filter") else hasattr(filter, attr)
        say(OK if has else BAD, f"filter.{attr}：{has}")
except Exception as e:
    say(BAD, f"导入 filter 失败：{e}")


section("4. 插件文件")

cands = [
    "/AstrBot/data/plugins/astrbot_plugin_vision_memory",
    os.path.join(os.getcwd(), "data/plugins/astrbot_plugin_vision_memory"),
    os.path.join(os.getcwd(), "astrbot_plugin_vision_memory"),
]
found = None
for c in cands:
    if os.path.isdir(c):
        found = c
        break

if found:
    say(OK, f"插件目录：{found}")
    for f in ("main.py", "metadata.yaml", "_conf_schema.json"):
        p = os.path.join(found, f)
        say(OK if os.path.exists(p) else BAD, f"  {f}：{'有' if os.path.exists(p) else '缺'}")
else:
    say(WARN, "没找到插件目录，手动指定路径再跑")


section("5. 数据目录")

d = "/AstrBot/data/plugin_data/astrbot_plugin_vision_memory"
say(OK if os.path.isdir(d) else WARN, f"数据目录：{d} {'存在' if os.path.isdir(d) else '不存在（还没发过图）'}")
p = os.path.join(d, "image_memory.jsonl")
if os.path.exists(p):
    n = sum(1 for _ in open(p, encoding="utf-8"))
    say(OK, f"记忆库：{n} 条")
    for i, line in enumerate(open(p, encoding="utf-8")):
        if i >= 3:
            break
        print(f"     {line.strip()[:160]}")
else:
    say(WARN, "记忆库还没生成")


section("结论")

bad = [r for r in results if r[0] == BAD]
if bad:
    print(f"{BAD} 有 {len(bad)} 项异常，优先看第 2 节（部件类名）。")
else:
    print(f"{OK} 环境检查通过。核心问题大概率在数据结构而非类名——")
    print("   按 TESTING.md 第 2.4 节加 [VM-DEBUG] 日志看真实数据。")
