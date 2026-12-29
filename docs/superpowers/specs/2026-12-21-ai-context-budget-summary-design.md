# AI 会话上下文管理：token 预算窗口 + 滚动摘要

日期：2026-12-21　范围：`server/features/ai`（新增 `tokens.py`、`context.py`）+ `server/core/settings` + `server/alembic`（迁移 0014）；`web/` 无改动

> 本规格是「A 会话内上下文管理」。跨会话记忆（B）另有规格，不在本文范围。

## 目标

1. 长对话里早期背景不再在第 4 轮后从模型上下文消失：超出预算的旧对话压成滚动摘要保留。
2. 每轮送进模型的会话历史有明确上限（token 预算），可按成本与模型情况在管理端即时调整。
3. 压缩失败不影响提问：摘要拿不到时照常回答，历史按预算硬裁。

成功标准：真实 DeepSeek key 跑一条 20 轮以上的会话，越过预算的那一轮触发压缩（`ai_usage` 出现 `kind='summarize'` 行），之后的回答仍能接上早期交代的背景；摘要失败的那一轮照常出答案。

## 背景与现状

- 多轮上文固定取最近 3 轮（`HISTORY_ROUNDS = 3`，2026-11-12 Web 改版规格），按条数截断，第 4 轮起直接丢失。
- 检索词为「上一条 user 提问 + 当前问题」拼接。
- 线上模型仍是 `deepseek-chat` / `deepseek-reasoner`。这两个名字不在当前 DeepSeek 定价页上（页面只列 `deepseek-flash`、`deepseek-v4-pro`，上下文 1M），它们的实际窗口未核实。因此预算不绑定任何模型窗口，做成设置项。
- 对话走 `AI_REASONER_MODEL`（OpenAI SDK 直连，`client.reasoner_stream`）；起草走 `client.chat_model()`（`AI_CHAT_MODEL`）。
- `ai_usage.kind` 为 `VARCHAR(32)`，无枚举约束。

## 已定决策

| 决策 | 结论 | 理由 |
|---|---|---|
| 做法 | 预算窗口 + 滚动摘要（三选一） | 用户选定；「只开窗口」「只调大轮数」留不下早期背景 |
| 预算 | 管理端设置 `ai.history_budget_tokens`，默认 16000 | 模型窗口不绑死；与限流同机制，即时可调 |
| token 计量 | 字符加权估算：中文 0.6 / 其他 0.3，向上取整 | DeepSeek 官方换算；不引入分词依赖（tiktoken 不是 DeepSeek 分词器） |
| 摘要模型 | `AI_CHAT_MODEL`（非推理），专用实例、超时 20 秒 | 摘要不需要思维链；便宜且快 |
| 触发点 | 提问时、检索之前 | 用户本就在等待；失败可硬裁兜底；不需要后台线程 |
| 滞回 | 压缩后窗口回落到预算的一半 | 每若干轮触发一次，而不是每轮 |
| 失败语义 | 硬裁 + 下轮重试，不向用户报错 | 摘要是增益，不是提问的前提 |
| 存储 | `ai_conversations.summary` + `summary_upto_id` | 随会话删除/淘汰；旧会话无需回填 |
| 预算边界 | 只约束会话历史 | 案例库上下文、B 的记忆注入各有独立上限 |

## 1. 上下文组装规则

### 1.1 记号

- `B`：预算，`settings.get("ai.history_budget_tokens")`。
- `M`：该会话全部消息，按 id 升序，每条 `{id, role, content}`。一轮 = 一条 user 消息及其后的 assistant 消息（落库成对写入，中断的轮不落库）。
- `q0`：开场问题，`M` 中第一条 user 消息（长度上限 500 字符，同 `ChatRequest`）。
- `w`：水位线 `summary_upto_id`，摘要已覆盖的最大消息 id；`NULL` 视为 0。
- `S`：现有摘要，可为空。

### 1.2 估算函数

`est_tokens(text) -> int`：CJK 字符计 0.6，其余字符计 0.3，求和后向上取整。CJK 指 Unicode 区段 `U+3000–303F`（中文标点）、`U+3400–4DBF`、`U+4E00–9FFF`、`U+F900–FAFF`、`U+FF00–FFEF`（全角符号）。放在 `features/ai/tokens.py`，纯函数。

### 1.3 开窗函数

开窗函数 `window(rounds, cap, base_tokens)` 只从未覆盖的消息（`id > w`）里取：

1. `base_tokens = est_tokens(S) + 30`（30 是固定标签开销）。从最新一轮往前逐轮纳入，直到再纳入一轮就会使 `base_tokens + Σ est(轮) > cap`。
2. **开场问题的开销**：开场问题不在窗口内时（它已被摘要覆盖，或窗口没有覆盖到它所在的那一轮），把 `cap` 减去 `est_tokens(q0)`。这与「先纳入、再从最旧一侧退出整轮直到总量 `≤ cap`」等价，且不会漏掉开场问题已被摘要覆盖的情况。
3. **例外**：无论如何至少保留最近一轮，即使这一轮自己就超过 `cap`。这是预算唯一不生效的情形。

实现分两个模块：`tokens.py` 放 `est_tokens`；`context.py` 放开窗、组装与压缩编排（`split_rounds` / `window` / `build_history` / `node_summarize` / `plan`）。

### 1.4 组装顺序

送给 `client.reasoner_stream` 的消息序列：

| 序 | 内容 | 出现条件 |
|---|---|---|
| 1 | `("system", SYSTEM_PROMPT)` | 总是 |
| 2 | `("human", "【此前对话】\n开场问题：<q0 原文>\n\n摘要：\n<S>")` | `S` 非空，或 `q0` 不在窗口内；两段各按需出现 |
| 3 | 窗口内各轮：`("human", q), ("ai", a)` | 窗口非空 |
| 4 | `("human", "【案例库上下文】…\n\n【工程师的问题】…")` | 总是（不变） |

- 序 2 里的开场问题原文**计入预算**（§1.3 第 2 步），上限因此成立。
- 检索词不变，仍是「上一条 user 提问 + 当前问题」。最近一轮总在窗口内，上一问总能取到。
- 不带 `conversation_id`（新会话）时，序列与现状完全一致。

## 2. 压缩：触发、滞回、失败

在 `chat_stream` 里，限速与日配额检查之后、`yield status(retrieving)` 之后、检索之前执行；仅在带 `conversation_id` 时执行。

1. `W = window(B)`；未覆盖的窗口外消息 `U = {m ∈ M : w < m.id < W.first_id}`。
2. `U` 为空 → 直接用 `W`，不调用模型。
3. `U` 非空 → 压缩：
   1. `Wh = window(B / 2)`；`Uh = {m ∈ M : w < m.id < Wh.first_id}`（`Uh ⊇ U`，必非空）。
   2. `S' = node_summarize(S, q0, Uh)`（见 §3）。
   3. 失败 → 用 `W`（按预算硬裁），不改摘要与水位线，本轮不重试；下一轮因 `U` 仍非空而自然重试。
   4. 成功 → 一条 `UPDATE` 同时写入 `summary = S'`、`summary_upto_id = Wh.first_id - 1`；本轮用 `Wh` 与 `S'` 组装。
4. 压缩后的总量 `≤ B/2 + 摘要上限 < B`（摘要上限见 §3），仍不超过预算。

滞回效果：压缩后窗口只占预算的一半，要再经过若干轮增长才会再次越过预算。

并发：同一会话被两个请求同时压缩时，两者基于同一份旧摘要各自产出，后写者覆盖先写者；摘要与水位线同语句写入，状态始终自洽，不需要加锁。

## 3. 压缩节点 `node_summarize`

`node_summarize(old_summary: str, opening_question: str, messages: list[dict], uid: str | None = None) -> str`，纯节点，失败抛异常，由 §2 的调用方处理。`uid` 只用于审计，与 `node_draft` 同形。

- **输入**：开场问题、现有摘要（可空）、待覆盖消息按序渲染为「用户：/助手：」。首次压缩长会话时输入可达约一个预算的量。
- **模型**：`client.summary_model()`，`ChatOpenAI(model=AI_CHAT_MODEL, temperature=0.2, timeout=20, max_tokens=1000)`，`lru_cache(maxsize=1)`，与 `chat_model()` 同端点同 key。不改动 `chat_model()` 本身（起草管线的超时语义不变）。
- **输出要求**（写进提示词）：中文，不超过 500 个汉字；保留用户的问题与目标、关键结论、已排除的原因、用户交代的环境/约束、未解决的问题；不写思维链与寒暄；纯文本分点。
- **后处理**：去首尾空白；为空视为失败（抛 `ValueError`）；超过 `SUMMARY_MAX_CHARS = 1000` 字符则截断并告警（1000 个汉字约 600 token，是 §2 第 4 步不等式的依据）。
- **审计**：成功与失败都记一行 `ai_usage`，`kind='summarize'`，含 token 与耗时。该 kind 不计入日配额（`_daily_used` 只数 `chat`/`draft`），也不额外经过限速。

## 4. 存储与迁移

### 4.1 迁移 `0014_ai_conversation_summary`

`ai_conversations` 加两列，均可空：

| 列 | 类型 | 含义 |
|---|---|---|
| `summary` | `Text` | 滚动摘要正文 |
| `summary_upto_id` | `Integer` | 水位线：摘要已覆盖的最大消息 id |

`downgrade` 删两列。走 Alembic，不改历史迁移。

### 4.2 `features/ai/repo.py`

- 新增 `context_state(conv_id) -> dict`：`{"summary", "summary_upto_id", "messages": [{id, role, content}]}`，消息按 id 升序。`all_messages`（会话详情用）不动。
- 新增 `save_summary(conv_id, summary, upto_id) -> None`：一条 `UPDATE ai_conversations SET summary=?, summary_upto_id=? WHERE id=?`。**不更新 `updated_at`**——压缩不是对话活动，不能改变会话列表排序。
- 删除会话与超量淘汰已是整行删除，摘要随之消失，无需改动。

旧会话两列为空，等同「只有窗口、没有摘要」：第一次越过预算时生成摘要，不需要回填。

## 5. `chat_stream` 流程变化

| 步骤 | 现状 | 改后 |
|---|---|---|
| 历史 | `_conversation_context` 取最近 6 条 | `context.plan(conv_id, uid)` 按 §1、§2 产出「前置消息 + 窗口轮次 + 上一问」 |
| 压缩 | 无 | `status(retrieving)` 之后、检索之前（§2） |
| 其余 | — | 限速、配额、检索、应答、落库、`sources`/`done` 全部不变 |

- SSE 事件协议不变，`web/` 无改动。压缩期间前端显示现有的「检索案例库中…」。
- `HISTORY_ROUNDS` 常量删除，不留按条数截断的第二条路径。
- 会话详情接口不返回摘要。

## 6. 设置项

`core/settings.py` 新增：

```python
SettingDef("ai.history_budget_tokens", 16000, "", _p_int, 2000, 200000, "server", "ai", "AI 历史上限", "token")
```

- 无 env 层（同 `ai.rate_limit`）；优先级链不变：DB 行 > 内置默认。
- 下限 2000 保证 §2 第 4 步的不等式成立（1000 + 600 < 2000）。
- 默认 16000 的依据：按 0.6 token/汉字约合两万七千汉字，折合 15–25 轮中文问答；按定价页 flash 档输入价，一轮满预算的输入不到一美分，且远低于任何已知的 DeepSeek 窗口。

## 7. 错误处理

| 场景 | 行为 |
|---|---|
| 摘要模型抛异常或超时 | 本轮按预算硬裁，照常回答；不改摘要与水位线；审计 `ok=0`；告警日志 `[ai-chat] 上下文压缩失败`；不发 `error` 事件 |
| 摘要输出为空 | 同上 |
| 摘要超长 | 截断到 1000 字符并采用，告警 |
| 最近一轮自己就超预算 | 仍保留该轮（§1.3 第 3 步） |
| 压缩途中客户端断开 | 压缩调用有 20 秒超时上限；应答侧沿用现有 `GeneratorExit` 语义（不落库、审计不丢） |
| 同一会话并发提问 | §2：后写覆盖，状态自洽 |

## 8. 测试与验收

### server pytest（先写失败测试）

`node_summarize` 用假实现替换；预算经 settings 覆盖为小值以便构造越界。

1. `est_tokens`：纯中文、纯 ASCII、中英混排、空串的取值与上取整。
2. 未越界：多轮短会话不调用压缩；消息序列与现状逐项一致，无前置消息。
3. 硬裁：预算只容两轮时窗口取最近两轮的完整四条，不出现半轮。
4. 触发：存在未覆盖消息时调用一次 `node_summarize`，实参为（旧摘要、开场问题、未覆盖消息）；之后落库的摘要与水位线等于 `Wh.first_id - 1`；序列顺序符合 §1.4。
5. 滞回：压缩后的下一轮不再触发；继续增长若干轮后再次触发。
6. 开场问题：`q0` 被挤出窗口后，前置消息含其原文，且计入预算。
7. 失败：`node_summarize` 抛异常 → 仍有答案；注入的历史不超过预算；摘要与水位线不变；`ai_usage` 多一行 `kind='summarize', ok=0`；无 `error` 事件。
8. 单轮超预算：最近一轮仍被保留。
9. 配额与限速：压缩不消耗日配额，不重复计数。
10. 迁移 0014：两列存在且可空，`downgrade` 可回退（`tests/test_migrations.py` 同款）。
11. 设置项：默认值、上下界拒绝（沿用 `tests/test_settings.py` 的写法）。
12. 更新现有断言：`test_chat_continuation_passes_history` 中「历史至多 3 对」的注释与上限改为按预算表述。

### 真实链路验收（dev 带真实 key）

- 用临时脚本（不进仓库）造一条 20 轮以上、早期交代过环境信息的长会话，确认越过预算那轮出现 `summarize` 审计行，之后的回答仍能接上早期背景。
- 对比审计里的 `prompt_tokens` 与估算值；偏差超过三成时在实施计划里调系数。
- 前端手动确认：压缩那轮仍显示「检索案例库中…」，无错误气泡；393×852 与 1920 两档各看一眼。

### 实施计划阶段用真实 key 验证的两点

1. DeepSeek 端点接受连续两条 human 消息（前置消息后紧接窗口首条 user 消息）。不接受时，改为把开场问题与摘要并入序 4 的 human 消息开头。
2. 压缩调用的实际耗时（审计 `duration_ms`），确认 20 秒超时合理。

## 非目标（YAGNI）

- 检索词改写（仍为上一问拼接）。
- 思维链进记忆或落库（沿用 2026-11-15 规格）。
- 跨会话记忆（B，另有规格）。
- 摘要单独配模型、前端展示摘要、会话详情返回摘要。
- 后台线程压缩、断线续传。
- LangGraph。
- 更换线上模型名（已上报，另行处理）。

## 环境一致性检查

- 无新 env 变量、无新外部服务、无新 Python 依赖；dev / 预发 / 生产同一实现，仅允许 DB 设置行的值不同。
- 新 SQL 用 SQLite 方言（`?` 占位），由 `core/db._translate` 翻译；表结构变更走 Alembic 0014。
- 摘要调用与起草管线同一 provider、同一 SDK、同一 key，无本地替身。
