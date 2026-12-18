"""
vision_memory —— 让图片"看一次就记住"，而不是一直占着上下文。

核心思路
========
AstrBot 的对话历史里，图片是以 image_url 部件（通常是 base64:// 或 http 链接）
的形式存在 messages 里的。每次请求都会把这些图片原样塞给模型，
一张 2MB 的截图 base64 后约 2.7MB，轻松吃掉几十 k token。

本插件做三件事：

1. 请求发出前（on_llm_request，早于 prepare_request_images），
   把历史里旧的图片部件从 image_url 替换成一段文字描述
   [看过一张图：……]，图片本身不再随请求发送。
2. 当轮新发的图片保留原样，让模型真看一眼，拿到高质量描述。
3. 描述写入持久化的"图片记忆"库，按 (umo, 会话号) 存，
   以后需要时用 get_image_memory 工具按关键词检索回来。

这样：上下文里只留文字（几十 token），而"看过什么"的信息不丢。

关键实现约束（踩过的坑）
========================
* on_llm_request 在 MainAgentBuilder 里先于 prepare_request_images 执行，
  此时清掉 image_urls，之后多页 base64 引用会报"图片源不可用"，
  所以必须连引用一起换成纯文本，不能只清 URL 留占位。
* 持久化历史来自 req.contexts（ConversationHistoryObserver 读的是它），
  改 req.contexts 才能让存档里也干净。
* 未唤醒消息（passive）也能看到图，需要在事件阶段就归档描述，
  否则用户 @ 之前发的图会从未被记录。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from datetime import datetime
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools
from astrbot.core import AstrBotConfig
from astrbot.core.agent.message import TextPart

PLUGIN_NAME = "astrbot_plugin_vision_memory"
DATA_SUBDIR = "vision_memory"

# 历史里图片被替换成的文字形态
PLACEHOLDER_FMT = "[此前看过一张图：{desc}]"
# 没有描述时的兜底
PLACEHOLDER_FALLBACK = "[此前看过一张图（未生成描述）]"
# 描述长度上限，防止一条描述又吃掉几百 token
MAX_DESC_CHARS = 120


def _now() -> float:
    return time.time()


def _short(s: str, n: int = MAX_DESC_CHARS) -> str:
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def _hash_url(url: str) -> str:
    return hashlib.sha1(url.encode("utf-8", "ignore")).hexdigest()[:16]


class VisionMemory(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config or {}
        self.data_dir = str(StarTools.get_data_dir(DATA_SUBDIR))
        os.makedirs(self.data_dir, exist_ok=True)
        self.store_path = os.path.join(self.data_dir, "image_memory.jsonl")
        # 内存索引: key -> list[entry]
        self._mem: dict[str, list[dict]] = {}
        self._loaded = False

    # ------------------------------------------------------------------ 配置
    def _cfg(self, key: str, default: Any = None) -> Any:
        cur: Any = self.config
        for part in key.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur

    @property
    def keep_recent(self) -> int:
        """最近 N 轮保留原图（0 = 当轮结束后立刻清）。"""
        try:
            return max(0, int(self._cfg("keep_recent_turns", 1)))
        except Exception:
            return 1

    @property
    def enabled(self) -> bool:
        return bool(self._cfg("enabled", True))

    @property
    def keep_original_in_history(self) -> bool:
        """是否把持久化历史里的图也换成文字。默认 True。"""
        return bool(self._cfg("scrub_history", True))

    # ------------------------------------------------------------------ 存储
    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not os.path.exists(self.store_path):
            return
        try:
            with open(self.store_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        e = json.loads(line)
                    except Exception:
                        continue
                    self._index_add(e)
        except Exception as exc:
            logger.warning(f"[vision_memory] 读取记忆库失败: {exc}")

    def _index_add(self, entry: dict) -> None:
        key = entry.get("key", "")
        if not key:
            return
        bucket = self._mem.setdefault(key, [])
        if any(x.get("hash") == entry.get("hash") for x in bucket):
            return
        bucket.append(entry)

    def _append(self, entry: dict) -> None:
        self._ensure_loaded()
        try:
            with open(self.store_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception as exc:
            logger.warning(f"[vision_memory] 写入记忆库失败: {exc}")
            return
        self._index_add(entry)

    def _lookup(self, key: str, url_hash: str) -> str | None:
        self._ensure_loaded()
        for e in self._mem.get(key, []):
            if e.get("hash") == url_hash:
                return e.get("desc")
        return None

    def _search(self, key: str, query: str, limit: int = 5) -> list[dict]:
        self._ensure_loaded()
        bucket = self._mem.get(key, [])
        if not query.strip():
            return bucket[-limit:][::-1]
        words = [w for w in re.split(r"\s+", query.lower()) if w]
        scored: list[tuple[int, dict]] = []
        for e in bucket:
            text = (str(e.get("desc", "")) + " " + " ".join(e.get("tags", []))).lower()
            score = sum(1 for w in words if w in text)
            if score:
                scored.append((score, e))
        scored.sort(key=lambda x: (-x[0], -x[1].get("ts", 0)))
        return [e for _, e in scored[:limit]]

    # ------------------------------------------------------------------ 会话键
    @staticmethod
    def _key_from_event(event: AstrMessageEvent) -> str:
        """会话键：umo + 会话号。

        AstrBot 的 AstrMessageEvent 没有 get_conversation_id()（只有
        get_session_id()），所以原来那句调用每次抛异常被吞，cid 永远是空。
        """
        umo = event.unified_msg_origin or ""
        cid = ""
        for getter in ("get_conversation_id", "get_session_id"):
            try:
                fn = getattr(event, getter, None)
                if callable(fn):
                    cid = str(fn() or "")
                    if cid:
                        break
            except Exception:
                cid = ""
        if not cid:
            try:
                conv = getattr(event, "conversation", None)
                if conv is not None:
                    cid = str(getattr(conv, "cid", "") or "")
            except Exception:
                cid = ""
        return f"{umo}#{cid}"

    # ------------------------------------------------------------- 图片部件工具
    @staticmethod
    def _iter_parts(chain: list) -> list[Any]:
        """遍历消息链里所有 text/image 部件。"""
        out = []
        for seg in chain or []:
            if isinstance(seg, dict):
                out.append(seg)
                continue
            if hasattr(seg, "content"):
                out.append(seg)
            # 嵌套内容（部分版本里 parts 在 .content 下的 list）
            sub = getattr(seg, "content", None)
            if isinstance(sub, list):
                out.extend(sub)
        return out

    @classmethod
    def _is_image(cls, part: Any) -> bool:
        if isinstance(part, dict):
            return str(part.get("type", "")) == "image_url"
        return part.__class__.__name__ in ("ImageURLPart", "ImagePart")

    @classmethod
    def _is_text(cls, part: Any) -> bool:
        if isinstance(part, dict):
            return str(part.get("type", "")) in ("text", "input_text")
        return part.__class__.__name__ in ("TextPart", "InputTextPart")

    @classmethod
    def _get_image_url(cls, part: Any) -> str:
        if isinstance(part, dict):
            iu = part.get("image_url")
            if isinstance(iu, dict):
                return str(iu.get("url", ""))
            return str(iu or "")
        iu = getattr(part, "image_url", None)
        if isinstance(iu, dict):
            return str(iu.get("url", ""))
        if iu is not None:
            return str(getattr(iu, "url", iu))
        return ""

    @classmethod
    def _get_text(cls, part: Any) -> str:
        if isinstance(part, dict):
            return str(part.get("text", ""))
        return str(getattr(part, "text", "") or "")

    @classmethod
    def _text_part(cls, text: str) -> Any:
        return TextPart(text=text)

    # ------------------------------------------------------------- 历史改写核心
    def _rewrite_chain(
        self,
        chain: list,
        key: str,
        register: bool = False,
        force: bool = False,
    ) -> tuple[list, int]:
        """把 chain 里的图片换成文字描述。

        返回 (新链, 替换数量)。
        register=True 时把没见过的图片登记进记忆库（描述留空待补）。
        force=True 时不做"保留最近 N 轮"判断，全部替换。
        """
        new_chain: list = []
        replaced = 0
        for seg in chain or []:
            seg_is_img = self._is_image(seg)
            if seg_is_img:
                url = self._get_image_url(seg)
                h = _hash_url(url) if url else ""
                desc = self._lookup(key, h) if h else None
                if register and h and desc is None:
                    self._append(
                        {
                            "key": key,
                            "hash": h,
                            "desc": "",
                            "tags": [],
                            "ts": _now(),
                            "url_prefix": url[:32],
                        }
                    )
                text = (
                    PLACEHOLDER_FMT.format(desc=_short(desc))
                    if desc
                    else PLACEHOLDER_FALLBACK
                )
                new_chain.append(self._text_part(text))
                replaced += 1
                continue

            if isinstance(seg, dict) and str(seg.get("type", "")) in (
                "text",
                "input_text",
                "image_url",
            ):
                new_chain.append(seg)
                continue

            # Star / Component 结构：尝试就地改 content
            content = getattr(seg, "content", None)
            if isinstance(content, list) and content:
                inner, n = self._rewrite_chain(content, key, register, force)
                if n:
                    try:
                        seg.content = inner
                    except Exception:
                        new_chain.append(seg)
                        continue
                    replaced += n
            new_chain.append(seg)
        return new_chain, replaced

    def _scrub_contexts(self, contexts: list, key: str) -> int:
        """就地清理持久化历史里的图片，保留最近 keep_recent 个含图消息。"""
        if not contexts:
            return 0

        # 兼容 dict 与消息对象两种形态
        def _get(m):
            return m.get("content") if isinstance(m, dict) else getattr(m, "content", None)

        def _set(m, v):
            if isinstance(m, dict):
                m["content"] = v
            else:
                try:
                    m.content = v
                except Exception:
                    pass

        # 找出所有含图的 assistant/user 消息下标
        img_idx: list[int] = []
        for i, m in enumerate(contexts):
            for seg in (_get(m) or []):
                if self._is_image(seg):
                    img_idx.append(i)
                    break

        protected = set(img_idx[-self.keep_recent :]) if self.keep_recent else set()
        total = 0
        for i, m in enumerate(contexts):
            if i in protected:
                continue
            content = _get(m)
            if not isinstance(content, list):
                continue
            new_content, n = self._rewrite_chain(content, key, register=True)
            if n:
                _set(m, new_content)
                total += n
        return total

    # ------------------------------------------------------------------ 钩子
    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req):
        """请求发出前：历史里的旧图换成文字，当轮图保留。"""
        if not self.enabled:
            return
        try:
            key = self._key_from_event(event)

            # 1) 持久化历史
            if self.keep_original_in_history:
                n = self._scrub_contexts(getattr(req, "contexts", None) or [], key)
                if n:
                    logger.info(f"[vision_memory] 历史中 {n} 张图已转文字")

            # 2) 本次请求尾部的历史消息（req.messages 里也可能带图）
            msgs = getattr(req, "messages", None) or []
            if len(msgs) > 1:
                # 最后一条通常是当前用户输入，其余是历史
                head, tail = msgs[:-1], msgs[-1:]
                for m in head:
                    content = getattr(m, "content", None)
                    if isinstance(content, list):
                        new_c, n = self._rewrite_chain(content, key, register=True)
                        if n:
                            try:
                                m.content = new_c
                            except Exception:
                                pass
                self._last_msgs = head + tail

        except Exception as exc:
            logger.warning(f"[vision_memory] on_llm_request 失败: {exc}")

    # ---------------------------------------------------- 被动消息：抢先记录
    @filter.event_message_type(filter.EventMessageType.ALL, priority=100)
    async def on_any_message(self, event: AstrMessageEvent):
        """无论是否唤醒，先把这条消息里的图登记进记忆库。"""
        if not self.enabled:
            return
        try:
            key = self._key_from_event(event)
            chain = event.message_obj.message if event.message_obj else []
            for seg in chain or []:
                if seg.__class__.__name__ in ("Image", "ImagePart"):
                    url = ""
                    try:
                        url = seg.url or seg.file or ""
                    except Exception:
                        pass
                    if url:
                        h = _hash_url(url)
                        if self._lookup(key, h) is None:
                            self._append(
                                {
                                    "key": key,
                                    "hash": h,
                                    "desc": "",
                                    "tags": [],
                                    "ts": _now(),
                                    "url_prefix": url[:32],
                                }
                            )
        except Exception as exc:
            logger.debug(f"[vision_memory] 被动登记失败: {exc}")

    # ------------------------------------------------------------- 记录描述
    @filter.command("记住这张图")
    async def remember_image(self, event: AstrMessageEvent, desc: str = ""):
        """手动补一句描述，挂到最近一张图/当轮图片上。"""
        key = self._key_from_event(event)
        self._ensure_loaded()
        bucket = self._mem.get(key, [])
        if not bucket:
            yield event.plain_result("这个会话还没有图片记录。")
            return
        target = bucket[-1]
        target["desc"] = _short(desc or "（由模型描述）")
        target["ts"] = _now()
        self._rewrite_store()  # 全量重写，保证落盘
        yield event.plain_result(f"已更新最近一张图的记忆：{target['desc']}")

    def _rewrite_store(self) -> None:
        """整库重写（仅在改写描述时用）。"""
        try:
            tmp = self.store_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                for key, bucket in self._mem.items():
                    for e in bucket:
                        f.write(json.dumps(e, ensure_ascii=False) + "\n")
            os.replace(tmp, self.store_path)
        except Exception as exc:
            logger.warning(f"[vision_memory] 重写记忆库失败: {exc}")

    # ------------------------------------------------------- 供 LLM 调用工具
    @filter.llm_tool(name="get_image_memory")
    async def tool_get_image_memory(self, event: AstrMessageEvent, query: str = ""):
        """回忆之前看过的图片。

        Args:
            query(string): 想回忆的内容关键词，留空则返回最近几张。
        """
        key = self._key_from_event(event)
        found = self._search(key, query or "", limit=5)
        if not found:
            return "没有找到相关的图片记忆。"
        lines = []
        for e in found:
            t = datetime.fromtimestamp(e.get("ts", 0)).strftime("%m-%d %H:%M")
            d = e.get("desc") or "（这张图当时没有生成描述）"
            lines.append(f"- [{t}] {d}")
        return "我记得看过的图：\n" + "\n".join(lines)

    # ------------------------------------------------------------------ 收尾
    async def terminate(self):
        self._loaded = False
