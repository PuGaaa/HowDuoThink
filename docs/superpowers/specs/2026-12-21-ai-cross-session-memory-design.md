# AI 对话迁 LangGraph + 跨会话记忆（处境档案 + 排错经历）

日期：2026-12-21　范围：`server/features/ai`（新增 `graph.py` 与 `memory/` 子包）+ `server/alembic`（迁移 0015）+ `server/features/users`（注销联动）+ `server/features/docs`（隐私政策默认文本）+ `web/`（记忆弹层）+ 文档同步

> 本规格是「B 跨会话记忆」，依赖 A 规格《AI 会话上下文管理》（`2026-12-21-ai-context-budget-summary-design.md`），先做 A 再做 B。
> 本规格取代 2026-11-15《AI 对话流式化》规格里「不引入 LangGraph」这条非目标。其余契约全部沿用：SSE 事件协议、失败不落库、思维链不落库、错误不泄露细节。
> 分两步交付：**B-1** = LangGraph 迁移 + 处境档案；**B-2** = 排错经历。下文每处标注属于哪一步。

## 目标

1. 对话管线改为 LangGraph `StateGraph` 编排，不挂 checkpointer；对外契约与现有保证不变。
2. **处境档案**：新会话不必重复交代背景，回答贴合用户处境。
3. **排错经历**：遇到相似问题时接上以前的排查脉络，但当时的结论不当事实。
4. 用户看得见、关得掉、清得掉。默认开启，不回溯旧会话。

成功标准：

- `tests/test_ai_stream.py`、`test_ai_conversations.py`、`test_ai_usage.py`、`test_ai_rate.py` 的断言迁到新结构后全部通过，事件顺序与审计语义逐条不变。
- 真实 key：一段会话里交代技术栈，开新会话后回答贴合该技术栈，提示词里有用户背景段。
- 应答流中途刷新页面：审计记失败、不落库、服务不卡。
- web 在 393×852 与 1920 两档下记忆弹层显示正常。

## 背景与现状

- 对话管线是纯节点加同步生成器：`chat_stream` 依次做限速、配额、检索、应答、落库，由路由层 `_sse_frames` 包成 SSE 帧。
- 2026-11-15 规格把「不引入 LangGraph」列为当时的非目标，`AGENTS.md` 第 28 行写的是「编排层自研纯节点（LangGraph 为 agentic 场景的演进路径）」。
- MySQL 上没有现成的 LangGraph Store：社区包 `langgraph-checkpoint-mysql` 只提供 saver，不提供 Store。存储因此自研。
- 账号注销走 `features/users/service.py` 里的注销事务（`repo.anonymize_user`）。
- app 端没有使用 AI 对话接口。
- 隐私政策默认文本在 `features/docs/service.py` 的 `DEFAULT_PRIVACY_POLICY`，随代码发布，管理端保存后覆盖。其中「AI 辅助处理」一节只覆盖投稿预览润色，没有提到 AI 排错助手的会话记录，也没有记忆。

### 探针结论（2026-12-21，一次性环境，langgraph 1.3.5）

1. **依赖可解析**：以项目整份 `requirements.lock` 为约束可以装上，`langchain-core` 仍是 1.7.4。新增 6 个包：`langgraph`、`langgraph-checkpoint`、`langgraph-prebuilt`、`langgraph-sdk`、`meteorjson`、`ormsgpack`。
2. **自定义流事件实时到达**：节点里逐 token 写出的事件，到达节奏与产出一致（约 55 ms），写出到达开销 0–2 ms。不需要 checkpointer。
3. **关闭同步流会等在跑的节点结束**。LangGraph 的 `BackgroundExecutor.__exit__` 对未完成任务执行等待，源码注释写明同步模式下只能取消尚未开始的节点。协作取消加守护线程关闭的组合实测：关闭阻塞 0 ms，节点在下一个增量处结束，审计落行，后续节点不再执行，没有残留线程。
4. **消费方断开后继续写入不抛错**，是静默丢弃。节点只能靠取消标志得知断开。
5. **其他**：节点异常原样抛到消费方；多线程共用同一个编译后的图正常；每次调用独占一个执行线程，结束即回收。
6. **`BaseStore` 只有两个抽象方法**：`batch` 和 `abatch`。`get` / `put` / `search` / `delete` / `list_namespaces` 都转成 Op 交给 `batch`。`delete` 等于 `PutOp(value=None)`。`search(query=…)` 把查询串原样放进 `SearchOp`，不在基类里向量化。自研子类要自己声明 `index_config`。

## 已定决策

| 决策 | 结论 | 理由 |
|---|---|---|
| 编排 | 现在迁到 LangGraph `StateGraph`，不挂 checkpointer | 用户选定；图的写法先立起来，后续工具调用类功能长在上面 |
| 对话记录 | 仍在 `ai_conversations` / `ai_messages` | 列表、删除、淘汰、A 的摘要都挂在这两张表上；社区 saver 不值得换 |
| 记忆内容 | 处境档案 + 排错经历，分两步 | 用户选定，先落地风险低的那一半 |
| 记忆存储 | 自研 `ai_memories` 表，封装成 LangGraph `BaseStore` 子类 | MySQL 无现成 Store；形状对齐，节点通过注入的 `store` 读写 |
| 写入时机 | 开新会话时，后台捕获上一个会话，每会话一次 | 不占问答路径；没有定时器；输入有界 |
| 开关 | 默认开启，可关、可清空 | 用户选定；默认关闭则几乎没人用上 |
| 旧会话 | 不回溯 | 当时没有这个功能 |
| 流式断开 | 协作取消 + 守护线程关闭 | LangGraph 关闭会等节点结束；包装层若阻塞可能卡住事件循环 |
| 召回时机 | 排在检索之后 | 复用检索已算好的查询向量，少一次向量化 |

## 1. 图编排与流式（B-1）

### 1.1 状态 `ChatState`

| 字段 | 含义 | 产出节点 |
|---|---|---|
| `uid` / `question` / `conversation_id` | 本次请求 | 输入 |
| `history` | A 的前置消息（此前对话）加窗口各轮，LangChain 消息元组 | 准备上下文 |
| `memory` | 记忆注入的文本段列表，可为空 | 召回记忆 |
| `prev_question` / `query` | 上一问与检索词 | 准备上下文 |
| `qvec` / `embed_model` | 查询向量与向量器名；向量不可用时为 `None` | 检索案例 |
| `chunks` | 案例片段 | 检索案例 |
| `answer` / `sources` | 完整答案与出处，供落库 | 流式应答 |

应答增量不进状态，走自定义流事件。

### 1.2 节点与顺序

`准备上下文 → 检索案例 → 召回记忆 → 流式应答 → 落库 → END`，边全是线性的。

| 节点 | 做什么 | 流事件 |
|---|---|---|
| 准备上下文 | A 的 §1、§2：开窗、必要时压缩 | 进入时先发 `status(retrieving)` |
| 检索案例 | 有向量器则先把 `query` 向量化，再取案例片段（现 `node_retrieve` 改为接受已算好的向量） | 无 |
| 召回记忆 | §4 | 无 |
| 流式应答 | 组装消息，消费 `client.reasoner_stream`，逐增量写出 | `status(thinking, hits)`，`reasoning`，`answer` |
| 落库 | §7 的落库部分 | `sources`，`done` |

- 节点函数仍是纯函数：上下文规划是 `features/ai/context.py` 的 `plan`（见 A 规格），其余在 `service.py`；`graph.py` 只做装配与编译，约 60 行。编译一次，`store=MemoryStore()`，不挂 checkpointer。
- 现有的「先拉起模型流再发 `status(thinking)`」技巧删除：应答节点的 `finally` 一定会执行，审计不再依赖它。

### 1.3 SSE 契约

事件类型、顺序、data 字段与 2026-11-15 规格完全一致，`web/` 的对话部分不改。

### 1.4 断开处理

每次调用建一个取消标志（`threading.Event`），经 `config["configurable"]["ai_cancel"]` 传给节点。

`chat_stream`：

```python
stream = graph.stream(inputs, {"configurable": {"ai_cancel": cancel}}, stream_mode="custom")
try:
    for ev in stream:
        yield ev
except GeneratorExit:
    cancel.set()  # 先通知节点
    threading.Thread(target=stream.close, daemon=True, name="ai-graph-close").start()
    raise
```

- **包装层绝不阻塞**：关闭 `stream` 会等到节点结束，而关闭可能落在事件循环线程上，一卡就是整个服务。守护线程持有 `stream` 的引用，垃圾回收不会抢着去关它。
- 路由层 `_sse_frames` 增加 `except GeneratorExit: events.close(); raise`，显式关闭内层生成器，不依赖垃圾回收。
- **应答节点**在每个增量之间检查标志。发现取消就停止消费模型流并关闭它；`finally` 里记审计，被取消记 `ok=0`。
- 落库节点在断开后不会执行（探针第 3 条），断开的轮不落库。
- 取消生效的上限是一个增量间隔。模型静默期间（如思考结束到正文开始）要等到下一个增量。
- 其余异常沿用现状：节点异常在 `chat_stream` 的 `except Exception` 里转 `error` 事件；`GeneratorExit` 是 `BaseException`，不会被它吞掉。

### 1.5 留在图之外的部分

可用性判断、限速、日配额、会话属主校验（开流前的 404）、SSE 帧化、捕获调度（§3）。开流前的 HTTP 语义不变。

### 1.6 线程

每个进行中的问答占用两个线程：迭代生成器的请求线程，加 LangGraph 的节点执行线程。断开时短暂多一个 `ai-graph-close`。捕获另起 `ai-memory-capture`（§3）。

## 2. 记忆存储

### 2.1 表 `ai_memories`

| 列 | 类型 | 含义 |
|---|---|---|
| `id` | `Integer` 自增主键 | 经历条目的对外 id |
| `uid` | `String(64)` 非空 | 属主 |
| `kind` | `String(16)` 非空 | `profile`（处境档案）/ `experience`（排错经历） |
| `key` | `String(36)` 非空 | 档案固定 `profile`；经历为来源会话 id |
| `value` | `Text` 非空 | JSON：档案为事实清单；经历为标题、问题、结论、标签 |
| `embedding` | `Text` 可空 | JSON 向量，只有经历有 |
| `embedding_model` | `String(64)` 可空 | 产出该向量的向量器名 |
| `created_at` / `updated_at` | `DateTime` 非空 | 时间戳 |

唯一键 `(uid, kind, key)`，索引 `(uid, kind, updated_at)`。

### 2.2 `MemoryStore(BaseStore)`（`features/ai/memory/store.py`，B-1）

- 命名空间 = `(uid, kind)`，键 = `key`。声明 `index_config = None`、`supports_ttl = False`。
- **`batch(ops)`**，逐个 Op 处理：

| Op | 行为 |
|---|---|
| `GetOp` | 返回 `Item(namespace, key, value, created_at, updated_at)`；没有则 `None` |
| `PutOp` | `value` 为 `None` 删行；否则同键覆盖并更新 `updated_at` |
| `SearchOp` | 只支持 `query is None` 且 `filter is None`：返回命名空间前缀下的条目，按 `updated_at` 倒序，应用 `limit` / `offset`，带向量与向量器名。`query` 或 `filter` 非 `None` 抛 `NotImplementedError` |
| `ListNamespacesOp` | 按前缀匹配，返回去重后的命名空间列表 |

- `abatch` 抛 `NotImplementedError`（全同步）。
- SQL 全部 SQLite 方言，经 `core/db` 执行；数据访问放 `memory/repo.py`。
- 相似度不在 Store 里做：召回节点自己拿向量算余弦（§4），这样能复用检索的向量。

## 3. 捕获（B-1 提取事实；B-2 增加经历）

- **触发**：`chat_stream` 通过限速与配额检查后，若本次不带 `conversation_id`（开新会话）且用户记忆开启，调用 `memory.schedule_capture(uid)`。它对每个用户有一把非阻塞锁：拿到就在守护线程里执行，拿不到直接返回。
- **选会话**：该用户最近一条 `capture_state='pending'` 且 `capture_attempts < 3` 的会话。不加空闲时间条件。两个标签页同时用同一个旧会话属边缘情况：旧会话被提前捕获，之后的新轮次不再进记忆。
- **输入**：开场问题、现有摘要（A）、全部未被摘要覆盖的消息。不按窗口截断，所以拿到的是整段会话且有界。
- **模型**：`client.memory_model()`，`ChatOpenAI(model=AI_CHAT_MODEL, temperature=0.1, timeout=30, max_tokens=1500)`，要求输出 JSON。
- **输出**：
  - B-1：`{"facts": ["…"]}`，是合并后的完整档案。提示词要求不超过 12 条、总计不超过 400 字，代码里超限则截断。
  - B-2 增加 `"experience": {"title", "problem", "conclusion", "tags": []}` 或 `null`；`null` 表示没有值得记的内容。
- **提取规则**（写进提示词）：只记用户明确说过、与排错相关的事实（技术栈、系统规模、团队角色、常遇故障类型、约束）；不从 AI 的回答里提取；不记密码、密钥、手机号、证件号、地址；已有档案里的内容不重复；用户说了新情况就以新情况为准。
- **写入**：档案 `put((uid, "profile"), "profile", …)`。B-2：经历 `put((uid, "experience"), <会话 id>, …)`，有向量器时把「标题、问题、结论」向量化后一并存入，并记向量器名。
- **状态流转**：`pending → done`；B-2 的 `experience` 为 `null` 时 `pending → skipped`。失败则 `capture_attempts` 加一，达到 3 次转 `failed`。
- **审计**：`kind='memory'`，`ok` 按结果。不占日配额，不经过限速。
- 新会话建立时按用户开关写入 `capture_state`：开启为 `pending`，关闭为 `NULL`。上线前已有的会话该列为 `NULL`，因此不会被捕获。

## 4. 召回（B-1 档案；B-2 经历）

召回记忆节点在检索之后执行：

1. 开关关闭 → 不注入任何记忆。
2. **处境档案**：`store.get((uid, "profile"), "profile")`，有则产出「用户背景」段。
3. **排错经历**（B-2）：`qvec` 可用时，用 `SearchOp(query=None)` 列出该用户的全部经历，只比较向量器名相同的条目，计算余弦，排除当前会话，取最高的 2 条且相似度不低于 0.5（`EXPERIENCE_MIN_SCORE`）。`qvec` 不可用时跳过经历。
4. 召回节点抛异常时记告警日志，本轮不注入记忆，照常回答。记忆是增益，不该拖垮提问。

注入上限：用户背景不超过 400 字；每条经历不超过 150 字。记忆注入不计入 A 的历史预算。

## 5. 提示词与消息顺序

- **系统提示词**末尾追加固定一段：
  > 如果提供了【用户背景】或【以前的排错经历】：用户背景只用于让步骤和命令贴合其技术环境，不要复述或评价这些信息；以前的排错经历只用于理解问题脉络，其中的结论是当时的判断，必须按案例库重新核实，不得作为事实或证据引用。
- **记忆内容放在数据消息里**，不进系统提示词，避免用户说过的话被当成指令。
- 记忆与 A 的「此前对话」**合并为一条前置 human 消息**，自上而下：

```
【用户背景】（AI 根据你以往的对话整理，可能有误）
- <事实>

【以前的排错经历】（仅供理解背景，结论未必正确）
- [日期] <标题>：<问题概要> → 当时结论：<结论概要>

【此前对话】
开场问题：<开场问题原文>

摘要：
<滚动摘要>
```

  空段省略；三段全空时不产生前置消息。
- 送给模型的完整顺序：系统提示 → 前置消息（如有）→ 窗口内各轮 → 案例库上下文加当前问题。

## 6. 用户可见与控制（B-1 开关与清空；B-2 经历列表与单条删除）

### 6.1 接口（均需登录）

| 方法与路径 | 作用 | 出参 |
|---|---|---|
| `GET /api/ai/memory` | 查看 | `{"enabled", "profile": {"facts", "updatedAt"} \| null, "experiences": [{"id", "title", "createdAt"}]}` |
| `PUT /api/ai/memory/preference` | 开关，请求体 `{"enabled": bool}` | `{"enabled"}` |
| `DELETE /api/ai/memory` | 清空该用户全部记忆 | `{"ok": true}` |
| `DELETE /api/ai/memory/experiences/{id}` | 删一条经历（B-2） | `{"ok": true}`；非本人或不存在返回 404 |

请求体用 Pydantic 模型（`memory/models.py`）。路由放 `features/ai/memory/router.py`，在 `main.py` 注册。经历列表按创建时间倒序，最多返回 50 条。

### 6.2 web

| 文件 | 改动 |
|---|---|
| `components/ai/ConversationList.vue` | 底部加「记忆」入口，点击向父级发事件；桌面侧栏与手机抽屉里都有 |
| `components/ai/MemoryModal.vue` | 新增。基于 `BaseModal`：开关、处境档案清单（只读）、排错经历列表（B-2，可单条删除）、「清空记忆」（二次确认） |
| `composables/useAiMemory.ts` | 新增。拉取、开关、清空、单条删除的状态与请求 |
| `composables/useApi.ts` | 补 `put` 与 `del`（现在只有 get / post / patch） |
| `pages/ai.vue` | 挂载 `MemoryModal` |

- 只在登录后展示，与 `/me` 页同一模式。
- 关闭开关后已有记忆保留，可随时清空或重新开启。
- 不做：编辑单条事实；app 端界面。

### 6.3 隐私政策

扩写默认文本 `DEFAULT_PRIVACY_POLICY` 的「AI 辅助处理」一节（随代码发布），说明：AI 排错助手的问题与对话会保存，并发送给 DeepSeek；开启记忆时会保存从对话中整理的用户背景与排错经历，可随时关闭或清空；注销账号时一并删除。线上若已在管理端保存过自定义文本，需运营同步补充。列入上线清单。

## 7. 删除与上限

- **落库节点**：应答完整结束后，组装 `sources`；不带会话 id 时新建会话（按开关写 `capture_state`）；成对写入 user 与 assistant 两条；超量淘汰最旧会话。与现状一致，只改一处：新建会话与写入消息放进同一事务。现状是两条独立语句，中途失败会留下空会话。
- **用户删除会话**：同一事务里删掉它对应的经历（B-2）。处境档案是合并后的结果，无法逐条撤销，保持不变。
- **清空记忆**：删除该用户全部 `ai_memories` 行，不影响会话记录。
- **注销账号**：注销事务里调用记忆模块的公开接口 `forget_user(conn, uid)`，同一事务删除其全部记忆。`features/users/service.py` 注销函数的文档说明同步更新。记忆含用户事实，不属于该函数现列的「无 PII、保留」范围。
- **管理端封禁**：不删记忆。被封禁用户无法登录，记忆不会被读写。
- **超量淘汰会话**：经历保留。每人经历上限 100 条（`EXPERIENCE_KEEP`），超出删最旧，在捕获写入后执行（B-2）。
- **处境档案**：每人一条。

## 8. 迁移 `0015_ai_memory`

| 表 | 变更 |
|---|---|
| `ai_memories` | 新建（§2.1） |
| `users` | 加 `ai_memory_enabled INTEGER NOT NULL DEFAULT 1` |
| `ai_conversations` | 加 `capture_state VARCHAR(16) NULL`、`capture_attempts INTEGER NOT NULL DEFAULT 0` |

`capture_state` 取值：`NULL`（不捕获）/ `pending` / `done` / `skipped` / `failed`。`downgrade` 逆操作。依赖 A 的迁移 0014。迁移在 B-1 一次做完，经历相关的列 B-2 直接使用。

## 9. 错误处理

| 场景 | 行为 |
|---|---|
| 应答节点模型异常 | 原样抛到 `chat_stream`，转 `error` 事件（文案不变）；节点 `finally` 审计 `ok=0`；不落库 |
| 客户端断开 | §1.4：节点停止、审计 `ok=0`、不落库、包装层不阻塞 |
| 检索或落库节点异常 | 转现有「服务暂时不可用」`error` 帧；落库失败时本轮对话不保存 |
| 召回记忆节点异常 | 告警日志，本轮不注入记忆，照常回答 |
| 捕获的模型调用失败或 JSON 解析失败 | 后台告警日志，`capture_attempts` 加一，3 次后 `failed` |
| 捕获输出超限 | 按上限截断后采用 |
| 向量器不可用 | 经历不向量化也不召回；处境档案不受影响 |
| 关闭开关 | 停止捕获与召回；已有记忆保留 |

## 10. 测试与验收

### server pytest（先写失败测试）

假存储沿用真实的 `MemoryStore` 加测试库；模型用假实现；捕获在测试里直接同步调用 `capture_once(uid)`，不起线程。

**图与流式（B-1）**

1. 现有四组测试的断言迁到新结构：事件顺序、落库内容、失败不落库、业务守卫的 `error` 事件、HTTP 契约、401 / 404、检索崩溃仍有 `error` 帧。
2. 断开：假模型流在下一个增量前停顿 0.5 秒，取若干事件后关闭生成器 → 关闭在 100 ms 内返回，节点在停顿结束后才收尾；收尾时已停止消费模型流、审计 `ok=0`、不落库，没有残留线程。
3. 取消标志在模型流两个增量之间被置位时，下一次迭代即退出。
4. 多个线程并发调用同一个编译后的图，各自事件数正确。

**存储（B-1）**

5. `batch` 的四种 Op 行为；`search(query=…)` 抛 `NotImplementedError`；`delete` 删行。
6. 隔离：A 用户读不到 B 用户的档案与经历。

**捕获（B-1 / B-2）**

7. 一次捕获把事实并入档案；超限截断。
8. B-2：`experience` 为 `null` 时状态转 `skipped` 且不存经历；有经历时存入并带向量。
9. 失败释放并重试，3 次后 `failed`；旧会话与关闭开关的会话不被捕获。
10. 不占日配额、不重复经过限速。

**召回（B-1 / B-2）**

11. 有档案时注入用户背景段；开关关闭时不注入。
12. B-2：只取相似度达标的前 2 条；排除当前会话；向量器名不同的不参与；`qvec` 不可用时不召回经历。
13. 召回节点抛异常时本轮照常有答案。
14. 消息顺序符合 §5；注入不超过上限。

**控制与联动（B-1 / B-2）**

15. 四个接口：查看、开关、清空、单条删除（含 404）。清空后召回为空。
16. B-2：删会话联动删经历；经历超过 100 条淘汰最旧。
17. 注销账号后该用户记忆行数为 0。
18. 迁移 0015：新表、新列、旧会话 `capture_state` 为 `NULL`，`downgrade` 可回退。

### 真实链路验收（dev 带真实 key）

- 第一段会话交代技术栈与环境；结束后开新会话，确认后台捕获成功（`ai_usage` 出现 `kind='memory'` 且 `ok=1`）。
- 新会话提问，确认提示词含用户背景段，回答贴合其技术栈。
- B-2：再开一段与以前经历相似的新会话，确认召回了对应的经历，且回答没有把当时的结论当事实引用。
- 应答流中途刷新页面：审计 `ok=0`、不落库，同时发起的另一个请求不受影响。
- web：393×852 与 1920 两档截图检查记忆弹层，并检查有无文本错位、样式叠加。

### 实施计划阶段用真实 key 验证的点

1. DeepSeek 接受连续两条 human 消息（前置消息后紧接窗口首条 user 消息）。A 规格的同一待验证项，B 之后是同一处。不接受时改为并入最后一条 human 消息开头。
2. 经历相似度阈值 0.5 是否合适。
3. 捕获调用的实际耗时，确认 30 秒超时合理；JSON 输出的稳定性，必要时启用 JSON 输出模式。

## 11. 文档同步

| 位置 | 改动 |
|---|---|
| `AGENTS.md` 第 28 行 | 改为「编排层 = LangGraph StateGraph，不挂 checkpointer，对话记录仍在 `ai_messages`；流式断开靠协作取消」 |
| `docs/出题总纲.md` 第二十四节 | 编排层决策行加注：2026-12 起已迁移至 LangGraph |
| `server/features/ai/client.py`、`service.py` 顶部说明 | 更新「纯节点预留、零返工」的表述 |
| `server/features/users/service.py` 注销函数文档 | 补充「`ai_memories` 一并删除」 |
| 隐私政策 | §6.3 |
| 2026-11-15 规格 | 不改。取代关系写在本规格开头 |

## 12. 对 A 规格的修订

- A 规格 §1.4 的序 2（前置消息）扩写为 §5 的三段式；「此前对话」段的内容与规则不变。
- A 的 `context.plan` 即本规格的「准备上下文」节点。
- A 规格里「预算只约束会话历史」不变，记忆注入有自己的上限。

## 非目标（YAGNI）

- 不用 checkpointer 取代会话表；不引入社区 MySQL saver。
- 不做记忆的编辑界面、跨用户共享、app 端界面。
- 不做定时或空闲触发的捕获。
- 换向量器后不重算已有经历的向量。
- 管理端封禁不删记忆。
- 不用 LangGraph 的异步接口，不挂子图。

## 环境一致性检查

- 新增依赖 `langgraph==1.3.5` 写入 `requirements.in` 并重新生成 lock；dev / 预发 / 生产同一版本。
- 无新 env 变量、无新外部服务。记忆存在同一套 MySQL 里，SQL 用 SQLite 方言，由 `core/db._translate` 翻译；表结构变更走 Alembic 0015。
- 捕获与应答用同一 provider、同一 SDK、同一 key，没有本地替身。
- 守护线程沿用 `features/ops/metrics.py` 的做法；与 `core/settings.py` 一样以单进程为前提。
