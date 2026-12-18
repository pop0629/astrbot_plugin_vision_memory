"""vision_memory 真实执行测试。

桩掉 astrbot 运行时（Context / Star / filter / message 部件），
直接实例化插件，跑 _rewrite_chain / _scrub_contexts / 钩子 / 工具。

运行：python3 tests/test_smoke.py
"""

import asyncio
import json
import os
import sys
import tempfile
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

ok = 0
total = 0


def check(name, cond, detail=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print(f"PASS  {name}")
    else:
        print(f"FAIL  {name}  {detail}")


# ---------------------------------------------------------------- 桩 astrbot
class _Logger:
    def debug(self, *a, **k):
        pass

    def info(self, *a, **k):
        pass

    def warning(self, *a, **k):
        print("  [warn]", *a)

    def error(self, *a, **k):
        print("  [err]", *a)


def _install_stubs(tmpdir):
    pkg = types.ModuleType("astrbot")
    pkg.__path__ = []
    sys.modules["astrbot"] = pkg

    api = types.ModuleType("astrbot.api")
    api.logger = _Logger()
    sys.modules["astrbot.api"] = api

    event_mod = types.ModuleType("astrbot.api.event")

    class AstrMessageEvent:
        pass

    class _Filter:
        class EventMessageType:
            ALL = "all"

        def on_llm_request(self, *a, **k):
            def deco(fn):
                fn._hook = "on_llm_request"
                return fn

            return deco

        def event_message_type(self, *a, **k):
            def deco(fn):
                fn._hook = "event_message_type"
                return fn

            return deco

        def command(self, *a, **k):
            def deco(fn):
                fn._hook = "command"
                return fn

            return deco

        def llm_tool(self, *a, **k):
            def deco(fn):
                fn._tool = True
                return fn

            return deco

    event_mod.AstrMessageEvent = AstrMessageEvent
    event_mod.filter = _Filter()
    sys.modules["astrbot.api.event"] = event_mod

    star_mod = types.ModuleType("astrbot.api.star")

    class Star:
        def __init__(self, context):
            self.context = context

        async def terminate(self):
            pass

    class StarTools:
        @staticmethod
        def get_data_dir(name):
            d = os.path.join(tmpdir, name)
            os.makedirs(d, exist_ok=True)
            return d

    star_mod.Context = object
    star_mod.Star = Star
    star_mod.StarTools = StarTools
    sys.modules["astrbot.api.star"] = star_mod

    core = types.ModuleType("astrbot.core")
    core.__path__ = []
    sys.modules["astrbot.core"] = core
    core.AstrBotConfig = dict
    sys.modules["astrbot.core"] = core

    msg = types.ModuleType("astrbot.core.agent.message")

    class TextPart:
        def __init__(self, text=""):
            self.type = "text"
            self.text = text

        def __repr__(self):
            return f"Text({self.text!r})"

    class ImageURLPart:
        def __init__(self, url=""):
            self.type = "image_url"
            self.image_url = {"url": url}

    class UserMessageSegment:
        def __init__(self, content=None):
            self.role = "user"
            self.content = content or []

    class AssistantMessageSegment:
        def __init__(self, content=None):
            self.role = "assistant"
            self.content = content or []

    msg.TextPart = TextPart
    msg.ImageURLPart = ImageURLPart
    msg.UserMessageSegment = UserMessageSegment
    msg.AssistantMessageSegment = AssistantMessageSegment
    sys.modules["astrbot.core.agent.message"] = msg

    agent = types.ModuleType("astrbot.core.agent")
    agent.__path__ = []
    agent.message = msg
    sys.modules["astrbot.core.agent"] = agent


# ---------------------------------------------------------------- 运行测试
async def main():
    tmpdir = tempfile.mkdtemp(prefix="vm_test_")
    _install_stubs(tmpdir)

    import main as plugin  # noqa: E402

    TextPart = sys.modules["astrbot.core.agent.message"].TextPart
    ImageURLPart = sys.modules["astrbot.core.agent.message"].ImageURLPart
    UserMessageSegment = sys.modules["astrbot.core.agent.message"].UserMessageSegment

    cfg = {
        "enabled": True,
        "keep_recent_turns": 1,
        "scrub_history": True,
    }
    inst = plugin.VisionMemory(None, cfg)
    KEY = "umo_test#cid_1"

    # ---- 1. 基本替换
    chain = [
        TextPart("看看这个"),
        ImageURLPart("base64://AAAA"),
        TextPart("什么情况"),
    ]
    new_chain, n = inst._rewrite_chain(chain, KEY, register=True)
    check("替换：计数 1", n == 1, n)
    check("替换：图片变文字", all(isinstance(x, TextPart) for x in new_chain),
          new_chain)
    check("替换：文字保留", new_chain[0].text == "看看这个")
    check("替换：占位以 [此前看过", new_chain[1].text.startswith("[此前看过"))

    # ---- 2. 记忆库登记
    h = plugin._hash_url("base64://AAAA")
    check("登记：已入库", inst._lookup(KEY, h) is not None)
    check("登记：描述为空", inst._lookup(KEY, h) == "")

    # ---- 3. 补描述后占位带描述
    inst._mem[KEY][-1]["desc"] = "一张白色猫咪的截图"
    inst._rewrite_store()
    chain2 = [ImageURLPart("base64://AAAA")]
    new2, _ = inst._rewrite_chain(chain2, KEY)
    check("描述：出现在占位里", "白色猫咪" in new2[0].text, new2[0].text)

    # ---- 4. 未知图片走兜底
    chain3 = [ImageURLPart("base64://UNKNOWN")]
    new3, _ = inst._rewrite_chain(chain3, KEY)
    check("兜底：未生成描述", "未生成描述" in new3[0].text, new3[0].text)

    # ---- 5. 只清旧图，保留最近 1 条
    ctx = [
        {"role": "user", "content": [TextPart("图1"), ImageURLPart("base64://P1")]},
        {"role": "assistant", "content": [TextPart("好的")]},
        {"role": "user", "content": [TextPart("图2"), ImageURLPart("base64://P2")]},
    ]
    n = inst._scrub_contexts(ctx, KEY)
    check("历史：清了 1 张", n == 1, n)
    check("历史：第一条已转文字",
          isinstance(ctx[0]["content"][1], TextPart))
    check("历史：最后一条保留原图",
          isinstance(ctx[2]["content"][1], ImageURLPart))

    # ---- 6. keep_recent_turns = 0 全清
    inst2 = plugin.VisionMemory(None, {**cfg, "keep_recent_turns": 0})
    ctx2 = [
        {"role": "user", "content": [ImageURLPart("base64://A")]},
        {"role": "user", "content": [ImageURLPart("base64://B")]},
    ]
    n = inst2._scrub_contexts(ctx2, KEY)
    check("全清：2 张", n == 2, n)
    check("全清：无 image_url 残留",
          all(not isinstance(p, ImageURLPart)
              for m in ctx2 for p in m["content"]))

    # ---- 7. 重复清理幂等
    n_again = inst2._scrub_contexts(ctx2, KEY)
    check("幂等：二次清理 0", n_again == 0, n_again)

    # ---- 8. 落盘与重载
    inst._ensure_loaded()
    path = inst.store_path
    check("落盘：文件存在", os.path.exists(path))
    inst3 = plugin.VisionMemory(None, cfg)
    got = inst3._lookup(KEY, h)
    check("重载：描述还在", got == "一张白色猫咪的截图", got)

    # ---- 9. 检索工具
    class Ev:
        unified_msg_origin = "umo_test"

        def get_conversation_id(self):
            return "cid_1"

    ev = Ev()
    out = await inst.tool_get_image_memory(ev, "猫咪")
    check("工具：命中猫咪", "白色猫咪" in out, out)
    out2 = await inst.tool_get_image_memory(ev, "完全无关的词")
    check("工具：无匹配给提示", "没有找到" in out2, out2)

    # ---- 10. 关闭开关
    inst_off = plugin.VisionMemory(None, {**cfg, "enabled": False})
    req = types.SimpleNamespace(
        contexts=[UserMessageSegment([ImageURLPart("base64://Z")])], messages=[])
    await inst_off.on_llm_request(ev, req)
    check("关闭：不清理",
          isinstance(req.contexts[0].content[0], ImageURLPart))

    # ---- 11. 钩子在开启时生效
    req2 = types.SimpleNamespace(
        contexts=[
            UserMessageSegment([ImageURLPart("base64://OLD1")]),
            UserMessageSegment([ImageURLPart("base64://NEW1")]),
        ],
        messages=[])
    await inst.on_llm_request(ev, req2)
    check("开启：旧图已转文字",
          isinstance(req2.contexts[0].content[0], TextPart),
          req2.contexts[0].content)
    check("开启：最近一张保留",
          isinstance(req2.contexts[1].content[0], ImageURLPart))

    # ---- 12. 长描述被截断
    long_desc = "很长的描述" * 100
    inst._mem[KEY][0]["desc"] = long_desc
    new4, _ = inst._rewrite_chain([ImageURLPart("base64://AAAA")], KEY)
    check("截断：不超过上限",
          len(new4[0].text) < plugin.MAX_DESC_CHARS + 20, len(new4[0].text))

# ---- 回归：cid 获取兼容 get_session_id ----
    # AstrBot 的 AstrMessageEvent 只有 get_session_id()，没有 get_conversation_id()
    _src = open(os.path.join(os.path.dirname(__file__), "main.py"), encoding="utf-8").read()
    check("key：兼容 get_session_id",
          "get_session_id" in _src and "get_conversation_id" in _src)
    check("key：按序遍历（conversation_id 后接 session_id）",
          _src.index('"get_conversation_id"') < _src.index('"get_session_id"'))
    check("日志：成功替换提到 INFO",
          'logger.info(f"[vision_memory] 历史中 {n} 张图已转文字")' in _src)

    print(f"\n--- vision_memory: {ok}/{total} ---")
    return 0 if ok == total else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

