# astrbot_plugin_vision_memory

让图片"看一次就记住"，而不是一直占着上下文。

## 解决什么问题

AstrBot 的对话历史里，图片以 `image_url` 部件（多为 `base64://`）原样保存。
每次请求都会把这些图重新发给模型——一张 2MB 截图 base64 后约 **2.7MB**，
轻松吃掉几万 token，而且越攒越多。

本插件把**旧图换成一句文字描述**，上下文里只剩几十 token，
但"看过什么"的信息保留，随时可以检索回来。

## 工作方式

```
用户发图
   ↓
[当轮] 模型看原图，生成描述
   ↓
[下一轮起] 原图 → [此前看过一张图：白色猫咪的截图]
   ↓
描述存进 image_memory.jsonl
   ↓
需要时：get_image_memory("猫咪") → 取回描述
```

## 安装

```bash
cd /AstrBot/data/plugins
git clone https://github.com/pop0629/astrbot_plugin_vision_memory.git
```

重启 AstrBot。

## 配置

| 项 | 默认 | 说明 |
|---|---|---|
| `enabled` | `true` | 总开关 |
| `keep_recent_turns` | `1` | 历史里保留原图的消息条数。`0` = 当轮结束立刻转文字，最省 token |
| `scrub_history` | `true` | 同时清持久化历史（`req.contexts`）里的图 |

## 手动记描述

```
/记住这张图 白色猫咪趴在键盘上
```

给最近一张图补一句描述，之后占位符里就是这句话。

## 工具

插件注册了 `get_image_memory` 工具，模型可主动调用：

```
query: 猫咪   → 返回相关图片记忆
query: (空)   → 返回最近 5 张
```

## 数据位置

```
/AstrBot/data/plugin_data/astrbot_plugin_vision_memory/image_memory.jsonl
```

每行一条：`{key, hash, desc, tags, ts, url_prefix}`。

## 实现要点（踩坑记录）

**1. 钩子必须在 `prepare_request_images` 之前**

`on_llm_request` 在 `MainAgentBuilder` 里先于 `prepare_request_images` 执行。
此时若只清掉 `image_urls` 而留下占位，之后多页 base64 引用会报"图片源不可用"。
所以**必须整条替换成纯文本部件**，不能只清 URL。

**2. 持久化历史来自 `req.contexts`**

`ConversationHistoryObserver` 读的是 `req.contexts`，改它才能让存档也干净。
只改 `req.messages` 的话，下一轮图又回来了。

**3. 未唤醒消息也要登记**

用户可能先发图再 @ 机器人。`event_message_type(ALL, priority=100)`
在事件阶段先登记图片，保证不会漏记。

**4. `_scrub_contexts` 要兼容两种形态**

历史消息可能是 `dict`（`{"role","content"}`）也可能是消息对象
（`UserMessageSegment`）。两种都要能读写 `content`。

## 测试

```bash
python3 tests/test_smoke.py
```

桩掉 astrbot 运行时后真实实例化插件跑 22 项，覆盖：
替换计数、文字保留、占位格式、登记去重、描述回填、
兜底提示、`keep_recent` 保留逻辑、幂等、落盘重载、
检索命中/未命中、开关关闭、长描述截断。

## 版本

- 1.0.0 首个可用版本
