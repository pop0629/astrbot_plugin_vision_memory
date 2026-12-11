# vision_memory 实机测试用例

按顺序做。每步给出：怎么操作、看什么、判定标准、失败时查哪里。

---

## 0. 准备

### 0.1 改配置让日志可见

`_conf_schema.json` 里没有日志开关，先临时提高日志级别。

`/AstrBot/data/cmd_config.json`：

```json
"log_level": "DEBUG"
```

重启后，插件所有 `logger.warning` 和部分 `debug` 都会打印。

### 0.2 找一个干净的会话

**不要用你正在聊的那个会话**——它的历史里已经有很多图，测试结论会被干扰。

新建一个私聊，或者找个平时不用的群。

### 0.3 记下判定基线

```bash
ls -la /AstrBot/data/plugin_data/astrbot_plugin_vision_memory/
```

现在应该只有目录、没有 `image_memory.jsonl`。

---

## 1. 冒烟：插件是否被加载

**操作**：重启 AstrBot，看启动日志。

**看什么**：

```
pip 依赖检查... (略)
插件 astrbot_plugin_vision_memory 加载成功
```

**判定**：
- ✅ 有「加载成功」
- ❌ 有 `ImportError` / `ModuleNotFoundError` → 第 1 节失败，看 1.1

### 1.1 加载失败排查

| 报错 | 原因 | 处理 |
|---|---|---|
| `ModuleNotFoundError: astrbot.core.agent.message` | 你的版本里这个模块路径不同 | 发我完整 traceback |
| `ImportError: cannot import name 'TextPart'` | 同上 | 发我完整 traceback |
| `ImportError: StarTools` | 版本差异 | 发我完整 traceback |

**这几种都可能，我的实现是按 v4.29.4 假设的，没在真机验证过类名。**

---

## 2. 核心：图片是否被转成文字

这是**最重要**的一步。整个插件就指望这个生效。

### 2.1 先看日志确认钩子真的在跑

**操作**：给机器人发一张图 + 一句文字，比如「看看这张图」。

**看什么**：日志里应该出现

```
[vision_memory] ...
```

如果**一条都没有**，说明钩子没触发。跳到 2.4。

### 2.2 看请求体里还剩几张图

这是最硬的证据。在 `/AstrBot/data/` 下找请求日志，或者开 AstrBot 的「LLM 请求日志」：

```bash
# AstrBot 一般把每次请求存在这里
ls -lt /AstrBot/data/llm_request_logs/ 2>/dev/null | head
ls -lt /AstrBot/data/logs/ 2>/dev/null | head
```

**看什么**：最新一次请求的 `messages` 里，历史消息中的 `"type": "image_url"` 数量。

**判定**：

| 现象 | 结论 |
|---|---|
| 历史里的图变成了 `{"type":"text","text":"[此前看过一张图…]"}` | ✅ 生效 |
| 历史里还是 `image_url` | ❌ 没生效，看 2.4 |
| 连当轮的图都没了 | ⚠️ 替换过头了，`keep_recent_turns` 设 1 |

### 2.3 省钱程度对比

**操作**：在同一个会话里连发 5 张图，每张间隔发一句话。

**看什么**：AstrBot 的 token 用量统计（面板 → 用量，或日志里的 `usage`）。

**判定**：
- ✅ 第 6 轮时，上下文 token 不再随图片线性暴涨
- ❌ 每轮都涨几万 → 没生效

### 2.4 没生效排查

按这个顺序查：

**① 钩子函数签名对不对**

```bash
grep -n '@filter.on_llm_request' -A 3 /AstrBot/data/plugins/astrbot_plugin_vision_memory/main.py
```

确认装饰器是 `@filter.on_llm_request()`（带括号）。

**② 图片部件类名对不对**

这是最可能的失败点。在服务器上跑：

```bash
cd /AstrBot
python3 -c "
import inspect
from astrbot.core.agent import message as m
print([n for n in dir(m) if 'Part' in n or 'Segment' in n])
"
```

把输出发我。如果类名和我假设的 `ImageURLPart` / `TextPart` 不一样，`_is_image` 就认不出来。

**③ 打个补丁先看数据长什么样**

在 `main.py` 的 `on_llm_request` 开头加一行临时日志：

```python
logger.warning(f"[VM-DEBUG] contexts={len(getattr(req,'contexts',[]) or [])} "
               f"msgs={len(getattr(req,'messages',[]) or [])}")
for i, m in enumerate((getattr(req, "contexts", None) or [])[:5]):
    c = m.get("content") if isinstance(m, dict) else getattr(m, "content", None)
    types = [type(p).__name__ if not isinstance(p, dict) else p.get("type") for p in (c or [])]
    logger.warning(f"[VM-DEBUG] ctx[{i}] types={types}")
```

然后发一张图，把 `[VM-DEBUG]` 的输出发我。**这一段能直接看出真实数据结构**，比猜快得多。

---

## 3. 记忆库是否写入

**操作**：发一张图后，检查

```bash
cat /AstrBot/data/plugin_data/astrbot_plugin_vision_memory/image_memory.jsonl | tail -3
```

**判定**：

| 现象 | 结论 |
|---|---|
| 有空 `desc` 的行 | ✅ 已登记（描述待补） |
| 文件不存在 | ❌ `_append` 没跑到，看 2.4 |
| 有多行重复的同一 `hash` | ❌ 去重失效 |

**每行的 `key` 字段**应该长这样：

```
aiocqhttp:GroupMessage:123456#conv_abc
```

如果是 `#` 结尾（没会话号），说明 `_key_from_event` 没取到 cid——不影响功能，但会导致不同会话的记忆混在一起。**看到这种情况告诉我。**

---

## 4. 记忆检索是否可用

### 4.1 让模型主动调用工具

**操作**：发一张图，然后下一轮说「**你刚才看到的那张图里有什么**」。

**看什么**：日志里有没有工具调用

```
get_image_memory(query=...)
```

**判定**：
- ✅ 模型调用了，并回答了图片内容
- ❌ 模型没调用 → 不算 bug，模型可能直接凭上下文里的占位符回答。本身占位符里就有描述

### 4.2 手动补描述

**操作**：

```
/记住这张图 白色猫咪趴在键盘上
```

然后下一轮看占位符是否变成这句。

**判定**：

| 现象 | 结论 |
|---|---|
| 回「已更新最近一张图的记忆：…」 | ✅ |
| 回「这个会话还没有图片记录」 | ❌ 登记没生效 |
| 无任何回复 | ❌ 命令没注册上 |

---

## 5. 边界用例

| # | 操作 | 期望 |
|---|---|---|
| 5.1 | `keep_recent_turns` 改 0，发图后再发一句话 | 当轮结束立刻转文字 |
| 5.2 | `keep_recent_turns` 改 3，连发 5 张 | 只保留最后 3 张原图 |
| 5.3 | 关掉 `enabled` | 图原样保留，日志无动作 |
| 5.4 | 关掉 `scrub_history` | `req.messages` 清理，`req.contexts` 不清理 |
| 5.5 | 发一张 5MB 大图 | 不崩，正常替换 |
| 5.6 | 会话里发 20 张图 | `image_memory.jsonl` 20 行，无重复 |
| 5.7 | 重启 AstrBot 后问旧图 | 记忆仍在（落盘） |

---

## 6. 最该先做的三件事

如果时间有限，只做这三步就能判断插件能不能用：

```
1. 发一张图 → grep '[vision_memory]' 日志       → 钩子在跑吗
2. 看请求体 → 历史里 image_url 变 text 了吗      → 核心功能生效吗
3. cat image_memory.jsonl                       → 记忆在写吗
```

第 2 步不过，后面全部无意义。

---

## 我需要你回传的

如果哪一步失败，把这些发我：

1. **`[VM-DEBUG]` 日志输出**（最重要的，直接暴露数据结构）
2. `python3 -c "from astrbot.core.agent import message as m; print(dir(m))"` 的输出
3. 完整的 traceback（如果有）

有了这些我能直接改对，不用再猜。
