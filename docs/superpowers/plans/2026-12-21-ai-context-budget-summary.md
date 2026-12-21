# AI 会话上下文管理（A）实施计划

> **给执行者：** 必须使用 subagent-driven-development（推荐）或 executing-plans 逐任务实现本计划。步骤用复选框 `- [ ]` 追踪。

**目标：** 把 AI 对话固定的 3 轮上文换成「token 预算窗口 + 滚动摘要」：历史有上限，早期背景以摘要保留，摘要失败不影响提问。

**架构：** 上文规划集中在新模块 `features/ai/context.py`（纯函数：开窗、组装、压缩编排），token 估算在 `features/ai/tokens.py`；`chat_stream` 只在检索前调用一次 `context.plan`。摘要存 `ai_conversations` 的两个新列，模型调用走 `client.summary_model()`（`deepseek-chat`）。不引入新依赖，不改前端。

**技术栈：** Python 3.12、FastAPI、PyMySQL（SQLite 方言 SQL 经 `core/db._translate` 翻译）、LangChain `ChatOpenAI`、Alembic、pytest（真实 MySQL 8 隔离库）、ruff。

**规格：** `docs/superpowers/specs/2026-12-21-ai-context-budget-summary-design.md`。执行者必须先读规格。

## 全局约束

- 在分支 `feat/ai-context-memory` 上做；每个任务单独提交，提交信息用 `feat(ai): …` / `test(ai): …` 前缀加中文说明。
- 所有函数签名带 type hints。日志不打印提问正文、密钥等敏感内容。
- 禁止读取或输出 `.env*` 文件的内容；需要环境变量时只经 shell `source`。
- SQL 一律 SQLite 方言（`?` 占位）。表结构只经 Alembic 新迁移改，不改历史迁移。
- `ai_messages.id` 是全局自增，测试不得假设某会话的 id 从 1 开始或连续；一律用 `repo.context_state` 读回真实 id。
- 测试依赖 MySQL 8。先确认容器在跑（`cd server && docker compose up -d mysql`，需要 Docker 守护进程）。测试命令统一写作：

  ```bash
  cd server && ( set -a; . ./.env.dev.local; set +a; .venv/bin/python -m pytest <目标> -q )
  ```

- 每个任务提交前 lint 必须通过（行宽 120）：`cd server && .venv/bin/ruff check . && .venv/bin/ruff format --check .`。计划里的测试代码若超宽，用 `.venv/bin/ruff format <改动的文件>` 自动换行后再提交，不要改动断言。
- 取值逐字来自规格：
  - 设置键 `ai.history_budget_tokens`，默认 `16000`，范围 `2000`–`200000`，无 env 层，scope `server`，group `ai`，label「AI 历史上限」，unit「token」。
  - `SUMMARY_MAX_CHARS = 1000`；`FIXED_OVERHEAD_TOKENS = 30`。
  - 摘要模型 `ChatOpenAI(model=config.AI_CHAT_MODEL, base_url=config.AI_BASE_URL, api_key=config.DEEPSEEK_API_KEY, temperature=0.2, timeout=20, max_tokens=1000)`。
  - 压缩后窗口上限为预算的一半。审计 `kind='summarize'`，不计入日配额，不经过限速。
- 失败语义：摘要失败只告警并按预算硬裁；不改摘要与水位线，不发 `error` 事件，不阻塞回答。
- 事件协议不变：`status(retrieving)` → `status(thinking)` → … → `sources` → `done`。`web/` 不改。
- 开工前：`server/tests/test_ai_stream 2.py` 是未跟踪的旧副本（ruff format 修复前的版本），pytest 会重复收集，任务 4 起会让它失败。**经用户同意后删除**，不要提交它。

## 评审聚焦点

1. **消息不成对**（连续两条 user，或缺少 assistant）：`split_rounds` 不能崩，窗口仍按整轮取舍。→ 任务 6、任务 8 各有一个测试。
2. **最新一轮自己就超预算**：必须仍保留它，否则追问失忆。→ 任务 6。
3. **开场问题已被摘要覆盖**（水位线越过它）：它的开销容易被漏算，实际注入就会超出预算。→ 任务 8 的滞回测试用预算 215 卡住这一点。
4. **摘要模型返回空白或超长**：空白算失败并走硬裁；超长截断到 1000 字符后采用。→ 任务 7、任务 9。
5. **管理端把预算调小后，老会话首次压缩的输入很大**：传给摘要器的应恰好是水位线到半预算窗口之间的全部消息，不截断也不多算。→ 任务 8。

## 文件结构

| 文件 | 职责 | 任务 |
|---|---|---|
| `server/features/ai/tokens.py`（新建） | `est_tokens` | 1 |
| `server/core/settings.py`（修改） | 注册预算设置项 | 2 |
| `server/alembic/versions/0014_ai_conversation_summary.py`（新建） | 两列迁移 | 3 |
| `server/features/ai/repo.py`（修改） | `context_state`、`save_summary`；删 `recent_messages` | 4 |
| `server/features/ai/client.py`（修改） | `summary_model()` | 5 |
| `server/features/ai/context.py`（新建） | `split_rounds`、`window`、`build_history`、`node_summarize`、`plan` | 6–8 |
| `server/features/ai/service.py`（修改） | `chat_stream` 接入；删 `HISTORY_ROUNDS`、`_conversation_context` | 9 |
| `server/tests/test_ai_tokens.py`（新建） | | 1 |
| `server/tests/test_ai_context.py`（新建） | 任务 6–8 的测试与共享夹具 | 6–8 |
| `server/tests/test_settings.py`（修改） | 追加预算设置项用例 | 2 |
| `server/tests/test_migrations.py`（修改） | 追加 0014 测试 | 3 |
| `server/tests/test_ai_conversations.py`、`tests/test_ai_stream.py`（修改） | 替换 `recent_messages` 用法；接入测试 | 4、9 |

---

### 任务 1：token 估算

**文件：**
- 新建：`server/features/ai/tokens.py`
- 测试：`server/tests/test_ai_tokens.py`

**接口：**
- 产出：`est_tokens(text: str) -> int`，供任务 6、8 使用。

- [ ] **步骤 1：写失败测试**

```python
"""AI token 估算：DeepSeek 官方换算（中文 0.6 / 其他 0.3，向上取整）。"""

from features.ai.tokens import est_tokens


def test_est_tokens_cjk_ascii_mixed_and_empty():
    assert est_tokens("") == 0
    assert est_tokens("中文") == 2  # 1.2 → 2
    assert est_tokens("abcd") == 2  # 1.2 → 2
    assert est_tokens("a") == 1  # 0.3 → 1
    assert est_tokens("中文ab") == 2  # 1.8 → 2
    assert est_tokens("中文abcd") == 3  # 2.4 → 3


def test_est_tokens_cjk_punctuation_and_fullwidth_count_as_cjk():
    assert est_tokens("，。") == 2  # U+3000–303F
    assert est_tokens("ＡＢ") == 2  # U+FF00–FFEF


def test_est_tokens_exact_at_whole_number_boundaries():
    assert est_tokens("中" * 5) == 3  # 恰好 3.0，不得因浮点误差进位成 4
    assert est_tokens("中" * 10) == 6
    assert est_tokens("a" * 10) == 3
```

- [ ] **步骤 2：跑测试确认失败**

运行：`pytest tests/test_ai_tokens.py -q`
预期：收集失败，`ModuleNotFoundError: features.ai.tokens`

- [ ] **步骤 3：实现 `est_tokens(text: str) -> int`**

CJK 字符区间：`U+3000–303F`、`U+3400–4DBF`、`U+4E00–9FFF`、`U+F900–FAFF`、`U+FF00–FFEF`。必须用整数运算求上限：`(6 * cjk + 3 * other + 9) // 10`，不要用浮点 `ceil`。

- [ ] **步骤 4：跑测试确认通过**

运行：`pytest tests/test_ai_tokens.py -q`
预期：3 passed

- [ ] **步骤 5：提交**

```bash
git add server/features/ai/tokens.py server/tests/test_ai_tokens.py
git commit -m "feat(ai): token 估算函数（中文 0.6 / 其他 0.3）"
```

---

### 任务 2：预算设置项

**文件：**
- 修改：`server/core/settings.py:57`（在 `ai.daily_limit` 那行之后插入一行）
- 测试：`server/tests/test_settings.py`（追加）

**接口：**
- 产出：`settings.get("ai.history_budget_tokens") -> int`，默认 16000。任务 8 读取它。
- 管理端设置页按 group 自动渲染，不改 admin。

- [ ] **步骤 1：写失败测试**

```python
def test_history_budget_tokens_default_and_bounds():
    _clear("ai.history_budget_tokens")
    assert settings.get("ai.history_budget_tokens") == 16000
    for bad, msg in ((1999, "不能小于 2000"), (200001, "不能大于 200000")):
        try:
            settings.update_many({"ai.history_budget_tokens": bad}, "tester")
        except ValueError as e:
            assert msg in str(e)
        else:
            raise AssertionError(f"应拒绝 {bad}")
    settings.update_many({"ai.history_budget_tokens": 4000}, "tester")
    assert settings.get("ai.history_budget_tokens") == 4000
    assert settings.source_of("ai.history_budget_tokens") == "db"
    assert "ai.history_budget_tokens" not in settings.client_config()  # scope=server 不下发
    _clear("ai.history_budget_tokens")
```

- [ ] **步骤 2：跑测试确认失败**

运行：`pytest tests/test_settings.py::test_history_budget_tokens_default_and_bounds -q`
预期：失败，`KeyError: 'ai.history_budget_tokens'`

- [ ] **步骤 3：注册设置项**

在 `REGISTRY` 的 AI 分组里加：

```python
SettingDef("ai.history_budget_tokens", 16000, "", _p_int, 2000, 200000, "server", "ai", "AI 历史上限", "token"),
```

- [ ] **步骤 4：跑测试确认通过**

运行：`pytest tests/test_settings.py -q`
预期：全部通过（新用例 1 passed，原有用例不受影响）

- [ ] **步骤 5：提交**

```bash
git add server/core/settings.py server/tests/test_settings.py
git commit -m "feat(ai): 管理端设置项 AI 历史上限（token 预算）"
```

---

### 任务 3：迁移 0014

**文件：**
- 新建：`server/alembic/versions/0014_ai_conversation_summary.py`
- 测试：`server/tests/test_migrations.py`（追加）

**接口：**
- 产出：`ai_conversations.summary TEXT NULL`、`ai_conversations.summary_upto_id INTEGER NULL`。任务 4 的 SQL 依赖这两列。

- [ ] **步骤 1：写失败测试**

```python
def test_0014_adds_summary_columns_and_downgrades(new_database):
    new_database()
    command.upgrade(migrate._cfg(), "0013_ai_conversations")
    engine = sa.create_engine(config.mysql_database_url())
    try:
        before = {c["name"] for c in sa.inspect(engine).get_columns("ai_conversations")}
        assert not {"summary", "summary_upto_id"} & before
        command.upgrade(migrate._cfg(), "head")
        cols = {c["name"]: c for c in sa.inspect(engine).get_columns("ai_conversations")}
        assert {"summary", "summary_upto_id"} <= cols.keys()
        assert cols["summary"]["nullable"] and cols["summary_upto_id"]["nullable"]
        command.downgrade(migrate._cfg(), "0013_ai_conversations")
        after = {c["name"] for c in sa.inspect(engine).get_columns("ai_conversations")}
        assert not {"summary", "summary_upto_id"} & after
    finally:
        engine.dispose()
```

- [ ] **步骤 2：跑测试确认失败**

运行：`pytest tests/test_migrations.py::test_0014_adds_summary_columns_and_downgrades -q`
预期：失败在 `assert {"summary", "summary_upto_id"} <= cols.keys()`（此时 head 仍是 0013，没有这两列）

- [ ] **步骤 3：写迁移文件**

`revision = "0014_ai_conversation_summary"`，`down_revision = "0013_ai_conversations"`，其余头部字段与 `0013_ai_conversations.py` 相同。`upgrade` 用 `op.add_column` 加两列（均可空），`downgrade` 用 `op.drop_column` 先删 `summary_upto_id` 再删 `summary`。

- [ ] **步骤 4：跑测试确认通过**

运行：`pytest tests/test_migrations.py -q`
预期：全部通过（含既有的 `test_replay_mysql` 空库重放）

- [ ] **步骤 5：提交**

```bash
git add server/alembic/versions/0014_ai_conversation_summary.py server/tests/test_migrations.py
git commit -m "feat(ai): 迁移 0014——ai_conversations 增加滚动摘要与水位线两列"
```

---

### 任务 4：数据访问 `context_state` / `save_summary`

**文件：**
- 修改：`server/features/ai/repo.py:66-72`（删除 `recent_messages`），在 `all_messages` 之后追加两个函数
- 测试：`server/tests/test_ai_conversations.py:62-72`、`:149`，`server/tests/test_ai_stream.py:154`（替换 `recent_messages` 用法）；`server/tests/test_ai_conversations.py` 追加一个用例

**接口：**
- 产出：
  - `context_state(conv_id: str) -> dict`：`{"summary": str | None, "summary_upto_id": int | None, "messages": [{"id": int, "role": str, "content": str}]}`，消息按 id 升序。
  - `save_summary(conv_id: str, summary: str, upto_id: int) -> None`：一条 `UPDATE`，不更新 `updated_at`。
- 任务 8、9 依赖以上两个函数。

- [ ] **步骤 1：写失败测试并替换旧用法**

追加到 `tests/test_ai_conversations.py`：

```python
def test_context_state_and_save_summary_do_not_touch_updated_at():
    uid = "u-ctx-state"
    conv_id = repo.create_conversation(uid, "上下文状态")
    assert repo.context_state(conv_id) == {"summary": None, "summary_upto_id": None, "messages": []}
    repo.append_messages(
        conv_id,
        [{"role": "user", "content": "问", "sources": None}, {"role": "assistant", "content": "答", "sources": []}],
    )
    state = repo.context_state(conv_id)
    assert [(m["role"], m["content"]) for m in state["messages"]] == [("user", "问"), ("assistant", "答")]
    assert set(state["messages"][0]) == {"id", "role", "content"}
    before = repo.get_conversation(conv_id, uid)["updated_at"]
    repo.save_summary(conv_id, "摘要", state["messages"][0]["id"])
    after = repo.context_state(conv_id)
    assert (after["summary"], after["summary_upto_id"]) == ("摘要", state["messages"][0]["id"])
    assert repo.get_conversation(conv_id, uid)["updated_at"] == before  # 压缩不是对话活动，不改会话排序
    assert "summary" not in service.conversation_detail(conv_id, uid)  # 会话详情不返回摘要
```

把三处 `repo.recent_messages(x, n)` 换成 `repo.all_messages(x)`，`test_append_and_recent` 里写成 `repo.all_messages(conv_id)[2:]`。既有断言不变。

- [ ] **步骤 2：跑测试确认失败**

运行：`pytest tests/test_ai_conversations.py -q`
预期：失败，`AttributeError: module 'features.ai.repo' has no attribute 'context_state'`

- [ ] **步骤 3：实现两个函数并删除 `recent_messages`**

`context_state` 两条查询：`SELECT summary, summary_upto_id FROM ai_conversations WHERE id=?` 与 `SELECT id, role, content FROM ai_messages WHERE conversation_id=? ORDER BY id ASC`。会话不存在时返回三个空值。`save_summary` 用 `db.ex`。

- [ ] **步骤 4：跑测试确认通过**

运行：`pytest tests/test_ai_conversations.py tests/test_ai_stream.py -q`
预期：全部通过

- [ ] **步骤 5：提交**

```bash
git add server/features/ai/repo.py server/tests/test_ai_conversations.py server/tests/test_ai_stream.py
git commit -m "feat(ai): 会话上下文状态读写，移除按条数取上文的 recent_messages"
```

---

### 任务 5：摘要模型实例

**文件：**
- 修改：`server/features/ai/client.py:57-66`（`chat_model()` 之后追加）
- 测试：`server/tests/test_ai_stream.py`（追加）

**接口：**
- 产出：`summary_model()`，`lru_cache(maxsize=1)`，构造参数见全局约束。任务 7 调用它。不改 `chat_model()`。

- [ ] **步骤 1：写失败测试**

```python
def test_summary_model_binds_chat_model_with_short_timeout(monkeypatch):
    """压缩专用实例：同 chat_model 的端点与 key，temperature 0.2、timeout 20、max_tokens 1000，且是单例。"""
    from core import config
    from features.ai import client

    captured = {}

    class _Fake:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(client, "ChatOpenAI", _Fake)
    client.summary_model.cache_clear()
    try:
        assert client.summary_model() is client.summary_model()
    finally:
        client.summary_model.cache_clear()
    assert captured == {
        "model": config.AI_CHAT_MODEL,
        "base_url": config.AI_BASE_URL,
        "api_key": config.DEEPSEEK_API_KEY,
        "temperature": 0.2,
        "timeout": 20,
        "max_tokens": 1000,
    }
```

- [ ] **步骤 2：跑测试确认失败**

运行：`pytest tests/test_ai_stream.py::test_summary_model_binds_chat_model_with_short_timeout -q`
预期：失败，`AttributeError: module 'features.ai.client' has no attribute 'summary_model'`

- [ ] **步骤 3：实现 `summary_model()`**

照 `chat_model()` 的写法（`@lru_cache(maxsize=1)`），构造参数取全局约束里的取值。

- [ ] **步骤 4：跑测试确认通过**

运行：`pytest tests/test_ai_stream.py -q`
预期：全部通过

- [ ] **步骤 5：提交**

```bash
git add server/features/ai/client.py server/tests/test_ai_stream.py
git commit -m "feat(ai): 压缩专用摘要模型实例（20 秒超时）"
```

---

### 任务 6：开窗与组装的纯函数

**文件：**
- 新建：`server/features/ai/context.py`
- 测试：`server/tests/test_ai_context.py`（新建）

**接口：**
- 消费：任务 1 的 `est_tokens`。
- 产出（任务 8、9 依赖）：
  - `FIXED_OVERHEAD_TOKENS = 30`
  - `split_rounds(messages: list[dict]) -> list[list[dict]]`
  - `window(rounds: list[list[dict]], cap: int, base_tokens: int) -> list[list[dict]]`
  - `build_history(summary: str, pin_question: str | None, rounds: list[list[dict]]) -> list[tuple[str, str]]`

- [ ] **步骤 1：写失败测试**

```python
"""AI 上下文规划：开窗、组装、压缩编排。摘要模型打桩，不触网。"""

import uuid
from types import SimpleNamespace

import pytest

import db
from features.ai import context, repo


def m(mid, role, text):
    return {"id": mid, "role": role, "content": text}


def ascii_round(first_id, tag, chars=100):
    """一轮 = user + assistant，每条 chars 个 ASCII 字符（10 字符 = 3 token，100 字符 = 30 token）。"""
    return [m(first_id, "user", tag + "x" * (chars - len(tag))), m(first_id + 1, "assistant", "y" * chars)]


@pytest.fixture
def ctx_uid():
    """每个用例独立的 uid，结束后清掉它的会话、消息与审计行。"""
    name = "u-ctx-" + uuid.uuid4().hex[:8]
    yield name
    db.ex("DELETE FROM ai_messages WHERE conversation_id IN (SELECT id FROM ai_conversations WHERE uid=?)", (name,))
    db.ex("DELETE FROM ai_conversations WHERE uid=?", (name,))
    db.ex("DELETE FROM ai_usage WHERE uid=?", (name,))


def test_split_rounds_groups_each_user_with_following_assistants():
    msgs = [m(1, "user", "q1"), m(2, "assistant", "a1"), m(3, "user", "q2"), m(4, "assistant", "a2")]
    assert [[x["id"] for x in r] for r in context.split_rounds(msgs)] == [[1, 2], [3, 4]]


def test_split_rounds_handles_unpaired_and_assistant_only():
    unpaired = [m(1, "user", "q1"), m(2, "user", "q2"), m(3, "assistant", "a2")]
    assert [[x["id"] for x in r] for r in context.split_rounds(unpaired)] == [[1], [2, 3]]
    assert [[x["id"] for x in r] for r in context.split_rounds([m(9, "assistant", "a")])] == [[9]]
    assert context.split_rounds([]) == []


def test_window_takes_newest_whole_rounds_within_cap():
    rounds = [ascii_round(1, "a"), ascii_round(3, "b"), ascii_round(5, "c"), ascii_round(7, "d")]  # 每轮 60 token
    assert [r[0]["id"] for r in context.window(rounds, cap=150, base_tokens=30)] == [5, 7]


def test_window_returns_all_rounds_when_they_fit():
    rounds = [ascii_round(1, "a"), ascii_round(3, "b")]
    assert context.window(rounds, cap=150, base_tokens=30) == rounds  # 30 + 60 + 60 = 150 恰好装下


def test_window_keeps_latest_round_even_if_it_alone_exceeds_cap():
    big = [m(1, "user", "x" * 4000), m(2, "assistant", "y" * 4000)]  # 2400 token
    assert [r[0]["id"] for r in context.window([big], cap=100, base_tokens=0)] == [1]
    assert [r[0]["id"] for r in context.window([big, ascii_round(3, "c")], cap=100, base_tokens=0)] == [3]


def test_build_history_without_preamble_when_nothing_pinned():
    rounds = [ascii_round(1, "a")]
    assert context.build_history(summary="", pin_question=None, rounds=rounds) == [
        ("human", rounds[0][0]["content"]),
        ("ai", rounds[0][1]["content"]),
    ]


def test_build_history_preamble_variants():
    rounds = [ascii_round(3, "b")]
    tail = [("human", rounds[0][0]["content"]), ("ai", rounds[0][1]["content"])]
    both = context.build_history("摘要S", "开场Q", rounds)
    assert both[0] == ("human", "【此前对话】\n开场问题：开场Q\n\n摘要：\n摘要S") and both[1:] == tail
    assert context.build_history("", "开场Q", rounds)[0] == ("human", "【此前对话】\n开场问题：开场Q")
    assert context.build_history("摘要S", None, rounds)[0] == ("human", "【此前对话】\n摘要：\n摘要S")
```

- [ ] **步骤 2：跑测试确认失败**

运行：`pytest tests/test_ai_context.py -q`
预期：收集失败，`ModuleNotFoundError: features.ai.context`

- [ ] **步骤 3：实现三个函数与常量**

- `split_rounds`：每条 user 消息开启新一轮，其后的 assistant 消息归入该轮；开头没有 user 的 assistant 自成一轮。
- `window`：从最新一轮往前逐轮纳入，直到再纳入一轮就会使 `base_tokens + Σ est_tokens(轮内各条)` 超过 `cap`。**至少保留最新一轮**。返回的轮保持时间升序。开场问题的开销不在这里处理（任务 8 通过调小 `cap` 处理）。
- `build_history`：前置消息格式见测试；两段都没有时不产生前置消息。前置消息用 `human` 角色，其后依次是各轮的 `("human", q)`、`("ai", a)`。

- [ ] **步骤 4：跑测试确认通过**

运行：`pytest tests/test_ai_context.py -q`
预期：7 passed

- [ ] **步骤 5：提交**

```bash
git add server/features/ai/context.py server/tests/test_ai_context.py
git commit -m "feat(ai): 上下文开窗与组装的纯函数"
```

---

### 任务 7：压缩节点 `node_summarize`

**文件：**
- 修改：`server/features/ai/context.py`
- 测试：`server/tests/test_ai_context.py`（追加）

**接口：**
- 消费：任务 5 的 `client.summary_model()`；`features.ai.usage.extract_tokens`、`usage.log_usage`。
- 产出：`node_summarize(old_summary: str, opening_question: str, messages: list[dict], uid: str | None = None) -> str`。失败抛异常，由任务 8 的 `plan` 处理。
- 产出常量：`SUMMARY_MAX_CHARS = 1000`、`SUMMARY_SYSTEM`、`SUMMARY_PROMPT`。

- [ ] **步骤 1：写失败测试**

```python
class _FakeSummaryModel:
    """替代 client.summary_model()：invoke 记录消息并返回固定内容，或抛 error。"""

    def __init__(self, content, error=None):
        self.content, self.error, self.calls = content, error, []

    def invoke(self, messages):
        self.calls.append(messages)
        if self.error:
            raise self.error
        return SimpleNamespace(
            content=self.content, response_metadata={"token_usage": {"prompt_tokens": 12, "completion_tokens": 5}}
        )


def _summarize_rows(uid):
    return db.q("SELECT ok FROM ai_usage WHERE uid=? AND kind='summarize'", (uid,))


def test_node_summarize_builds_prompt_and_audits_ok(monkeypatch, ctx_uid):
    from features.ai import client

    fake = _FakeSummaryModel("  新摘要\n")
    monkeypatch.setattr(client, "summary_model", lambda: fake)
    out = context.node_summarize("旧摘要", "第一问的原文", [m(1, "user", "问1"), m(2, "assistant", "答1")], uid=ctx_uid)
    assert out == "新摘要"
    system, human = fake.calls[0]
    assert system == ("system", context.SUMMARY_SYSTEM) and human[0] == "human"
    for part in ("第一问的原文", "旧摘要", "用户：问1", "助手：答1"):  # 开场问题、现有摘要、新增对话都进了提示词
        assert part in human[1]
    assert [(int(r["ok"]),) for r in _summarize_rows(ctx_uid)] == [(1,)]


def test_node_summarize_empty_output_raises_and_audits_failure(monkeypatch, ctx_uid):
    from features.ai import client

    monkeypatch.setattr(client, "summary_model", lambda: _FakeSummaryModel("   "))
    with pytest.raises(ValueError):
        context.node_summarize("", "开场问题", [m(1, "user", "问1")], uid=ctx_uid)
    assert [int(r["ok"]) for r in _summarize_rows(ctx_uid)] == [0]


def test_node_summarize_truncates_overlong_output(monkeypatch, ctx_uid):
    from features.ai import client

    monkeypatch.setattr(client, "summary_model", lambda: _FakeSummaryModel("摘" * 1500))
    out = context.node_summarize("", "开场问题", [m(1, "user", "问1")], uid=ctx_uid)
    assert len(out) == context.SUMMARY_MAX_CHARS == 1000
    assert [int(r["ok"]) for r in _summarize_rows(ctx_uid)] == [1]


def test_node_summarize_model_error_audits_failure_and_reraises(monkeypatch, ctx_uid):
    from features.ai import client

    monkeypatch.setattr(client, "summary_model", lambda: _FakeSummaryModel("", error=RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        context.node_summarize("", "开场问题", [m(1, "user", "问1")], uid=ctx_uid)
    assert [int(r["ok"]) for r in _summarize_rows(ctx_uid)] == [0]
```

- [ ] **步骤 2：跑测试确认失败**

运行：`pytest tests/test_ai_context.py -q -k node_summarize`
预期：4 个用例失败，`AttributeError: module 'features.ai.context' has no attribute 'node_summarize'`

- [ ] **步骤 3：实现 `node_summarize`**

- 调用 `client.summary_model().invoke([("system", SUMMARY_SYSTEM), ("human", prompt)])`。
- `SUMMARY_SYSTEM`：`"你是技术对话的摘要助手，只输出摘要正文。"`
- `SUMMARY_PROMPT` 用 `str.format` 的三个占位：`opening`、`old_summary`、`transcript`。正文逐字如下：

```
把「新增对话」并入「现有摘要」，输出合并后的新摘要，供后续对话作为上文使用。

要求：
- 中文，不超过 500 个汉字，纯文本分点
- 保留：用户的问题与目标、关键结论、已排除的原因、用户交代的环境/约束、未解决的问题
- 不写思维链、不写寒暄、不复制大段原文
- 开场问题单独给出，只作为理解脉络的锚点，不必复述

【开场问题】
{opening}

【现有摘要】
{old_summary}

【新增对话】
{transcript}
```

- `old_summary` 为空时填 `（无）`。`transcript` 每条一行：user 写「用户：」，assistant 写「助手：」。
- 后处理：`strip`；为空抛 `ValueError`；超过 `SUMMARY_MAX_CHARS` 截断并 `logger.warning`。
- 审计照 `node_answer_stream` 的写法：`finally` 里恰好记一行 `usage.log_usage(uid, "summarize", pin, pout, duration_ms, ok=ok)`，成功、异常、空输出三条路径都覆盖。

- [ ] **步骤 4：跑测试确认通过**

运行：`pytest tests/test_ai_context.py -q`
预期：11 passed

- [ ] **步骤 5：提交**

```bash
git add server/features/ai/context.py server/tests/test_ai_context.py
git commit -m "feat(ai): 压缩节点 node_summarize（增量摘要、超长截断、审计）"
```

---

### 任务 8：压缩编排 `plan`

**文件：**
- 修改：`server/features/ai/context.py`
- 测试：`server/tests/test_ai_context.py`（追加）

**接口：**
- 消费：任务 4 的 `repo.context_state`、`repo.save_summary`；任务 6 的三个纯函数；任务 7 的 `node_summarize`；`core.settings.get("ai.history_budget_tokens")`。
- 产出：
  - `@dataclass(frozen=True) class ContextPlan`：`history: list[tuple[str, str]]`、`prev_question: str | None`、`compressed: bool = False`、`hard_trimmed: bool = False`。
  - `plan(conv_id: str, uid: str, budget: int | None = None) -> ContextPlan`。`budget` 为 `None` 时读设置项。任务 9 调用它。
- `context.py` 用 `from core import settings`，并在函数体内调用 `settings.get(...)`（不要 `from core.settings import get`，任务 9 的测试靠替换 `settings.get` 来调小预算）。

- [ ] **步骤 1：写失败测试**

```python
def seed_round(conv_id, tag, chars=100):
    """绕过模型直接落一轮（每轮 60 token），返回本轮首条消息的真实 id。"""
    before = len(repo.context_state(conv_id)["messages"])
    repo.append_messages(
        conv_id,
        [{"role": "user", "content": tag + "x" * (chars - len(tag)), "sources": None},
         {"role": "assistant", "content": "y" * chars, "sources": []}],
    )
    return repo.context_state(conv_id)["messages"][before]["id"]


def test_plan_returns_all_rounds_without_calling_summarizer(ctx_uid, monkeypatch):
    calls = []
    monkeypatch.setattr(context, "node_summarize", lambda *a, **k: calls.append(a) or "不应被调用")
    conv_id = repo.create_conversation(ctx_uid, "短会话")
    seed_round(conv_id, "q0")
    seed_round(conv_id, "q1")
    plan = context.plan(conv_id, ctx_uid, budget=1000)
    assert [(role, text[:2]) for role, text in plan.history] == [("human", "q0"), ("ai", "yy"), ("human", "q1"), ("ai", "yy")]
    assert plan.prev_question.startswith("q1")
    assert calls == [] and plan.compressed is False and plan.hard_trimmed is False


def test_plan_compresses_uncovered_overflow_and_saves_watermark(ctx_uid, monkeypatch):
    seen = {}

    def fake_summarize(old_summary, opening_question, messages, uid=None):
        seen.update(old=old_summary, opening=opening_question, ids=[x["id"] for x in messages], uid=uid)
        return "新摘要"

    monkeypatch.setattr(context, "node_summarize", fake_summarize)
    conv_id = repo.create_conversation(ctx_uid, "长会话")
    for i in range(4):
        seed_round(conv_id, f"q{i}")
    plan = context.plan(conv_id, ctx_uid, budget=200)
    msgs = repo.context_state(conv_id)["messages"]
    # 全预算窗口（扣开场问题 30 后上限 170）= 第 3、4 轮；第 1、2 轮在窗口外且未被覆盖 → 压缩
    # 半预算窗口（上限 100 − 30 = 70）= 仅第 4 轮 → 待摘要 = 第 1–3 轮，共 6 条
    assert (seen["old"], seen["uid"]) == ("", ctx_uid) and seen["opening"].startswith("q0")
    assert seen["ids"] == [x["id"] for x in msgs[:6]]
    assert plan.compressed is True and plan.hard_trimmed is False
    assert plan.history[0] == ("human", "【此前对话】\n开场问题：" + seen["opening"] + "\n\n摘要：\n新摘要")
    assert [(role, text[:2]) for role, text in plan.history[1:]] == [("human", "q3"), ("ai", "yy")]
    assert plan.prev_question.startswith("q3")
    saved = repo.context_state(conv_id)
    assert (saved["summary"], saved["summary_upto_id"]) == ("新摘要", msgs[6]["id"] - 1)


def test_plan_hard_trims_when_summarizer_fails(ctx_uid, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("模型挂了")

    monkeypatch.setattr(context, "node_summarize", boom)
    conv_id = repo.create_conversation(ctx_uid, "失败硬裁")
    for i in range(4):
        seed_round(conv_id, f"q{i}")
    plan = context.plan(conv_id, ctx_uid, budget=200)
    assert plan.hard_trimmed is True and plan.compressed is False
    assert plan.history[0] == ("human", "【此前对话】\n开场问题：q0" + "x" * 98)
    assert [(role, text[:2]) for role, text in plan.history[1:]] == [("human", "q2"), ("ai", "yy"), ("human", "q3"), ("ai", "yy")]
    saved = repo.context_state(conv_id)
    assert (saved["summary"], saved["summary_upto_id"]) == (None, None)


def test_plan_hysteresis_and_pinned_opening_question_cost(ctx_uid, monkeypatch):
    calls = []
    monkeypatch.setattr(
        context, "node_summarize", lambda old, opening, messages, uid=None: calls.append(old) or f"摘要{len(calls)}"
    )
    conv_id = repo.create_conversation(ctx_uid, "滞回")
    for i in range(4):
        seed_round(conv_id, f"q{i}")
    first = context.plan(conv_id, ctx_uid, budget=200)
    assert first.compressed is True and len(calls) == 1
    seed_round(conv_id, "q4")
    second = context.plan(conv_id, ctx_uid, budget=200)
    assert second.compressed is False and len(calls) == 1  # 压缩后窗口只占一半，加一轮仍不触发
    seed_round(conv_id, "q5")
    third = context.plan(conv_id, ctx_uid, budget=215)
    # 预算 215：开场问题已被摘要覆盖，必须扣掉它的 30 token（有效上限 185）才只装得下 2 轮并触发；
    # 漏算则 32 + 180 = 212 ≤ 215 装下 3 轮，不会触发
    assert third.compressed is True and len(calls) == 2 and calls[1] == "摘要1"


def test_plan_budget_shrunk_feeds_all_overflow_to_summarizer(ctx_uid, monkeypatch):
    """评审聚焦点 5：预算被调小后，老会话首次压缩的输入恰好是水位线到半预算窗口之间的全部消息。"""
    seen = []
    monkeypatch.setattr(
        context, "node_summarize", lambda old, opening, messages, uid=None: seen.append([x["id"] for x in messages]) or "新摘要"
    )
    conv_id = repo.create_conversation(ctx_uid, "预算调小")
    for i in range(6):
        seed_round(conv_id, f"q{i}")  # 6 轮从未压缩
    plan = context.plan(conv_id, ctx_uid, budget=200)
    msgs = repo.context_state(conv_id)["messages"]
    # 全预算窗口 = 第 5、6 轮；半预算窗口 = 仅第 6 轮 → 待摘要 = 第 1–5 轮，共 10 条
    assert seen == [[x["id"] for x in msgs[:10]]]
    assert plan.compressed is True


def test_plan_with_lone_user_message_does_not_crash(ctx_uid, monkeypatch):
    """评审聚焦点 1：消息不成对（末尾一条孤立的 user）时按整轮开窗，不崩。"""
    monkeypatch.setattr(context, "node_summarize", lambda *a, **k: "新摘要")
    conv_id = repo.create_conversation(ctx_uid, "不成对")
    seed_round(conv_id, "q0")
    repo.append_messages(conv_id, [{"role": "user", "content": "孤立的追问", "sources": None}])
    plan = context.plan(conv_id, ctx_uid, budget=1000)
    assert [(role, text[:2]) for role, text in plan.history] == [("human", "q0"), ("ai", "yy"), ("human", "孤立")]
    assert plan.prev_question == "孤立的追问" and plan.compressed is False
```

- [ ] **步骤 2：跑测试确认失败**

运行：`pytest tests/test_ai_context.py -q -k plan`
预期：6 个用例失败，`AttributeError: ... has no attribute 'plan'`

- [ ] **步骤 3：实现 `ContextPlan` 与 `plan`**

按规格 §1.3、§2：

1. `B = budget`（为 `None` 时读 `settings.get("ai.history_budget_tokens")`）；读 `repo.context_state(conv_id)`。
2. `w = summary_upto_id or 0`；未覆盖消息 = `id > w` 的消息；`rounds = split_rounds(未覆盖消息)`。`rounds` 为空时直接返回 `ContextPlan([], None)`。
3. `q0` = 全部消息里第一条 user 消息。开场问题不在窗口内时有两种情况：它已被摘要覆盖（`q0.id <= w`，恒定不在窗口内），或窗口没有覆盖到它所在的那一轮。两种情况下传给 `window` 的上限都是「原上限 − `est_tokens(q0)`」。
4. 全预算窗口 `W = window(rounds, B − pin, base)`，其中 `base = est_tokens(S) + FIXED_OVERHEAD_TOKENS`，`pin` 按上一步的规则取 `est_tokens(q0)` 或 0。q0 未被摘要覆盖时先用 `pin = 0` 开窗，若结果没有覆盖到第一轮，再用 `pin = est_tokens(q0)` 重开一次。
5. 窗口外未覆盖消息 `U` = `id < W[0][0]["id"]` 的未覆盖消息。`U` 为空：返回 `build_history(S, 需要钉住的开场问题, W)`，`hard_trimmed=False`。
6. `U` 非空：半预算窗口 `Wh = window(rounds, B // 2 - pin, base)`，`Uh` = `id < Wh[0][0]["id"]` 的未覆盖消息。走到这里说明全预算窗口已没有覆盖到第一轮，所以这里的 `pin` 就是 `est_tokens(q0)`（q0 存在时）。调 `node_summarize(S, q0, Uh, uid=uid)`：
   - 抛异常：`logger.warning("[ai-chat] 上下文压缩失败 uid=%s conversation=%s", uid, conv_id, exc_info=True)`，返回 `build_history(S, …, W)` 且 `hard_trimmed=True`。
   - 成功：`repo.save_summary(conv_id, 新摘要, Wh[0][0]["id"] - 1)`，返回 `build_history(新摘要, …, Wh)` 且 `compressed=True`。
7. 「需要钉住的开场问题」：q0 存在且不在所用的窗口里时传入 q0 原文，否则传 `None`。
8. `prev_question` = 全部消息里最后一条 user 消息的正文（最新一轮总在窗口内）。

- [ ] **步骤 4：跑测试确认通过**

运行：`pytest tests/test_ai_context.py -q`
预期：17 passed

- [ ] **步骤 5：提交**

```bash
git add server/features/ai/context.py server/tests/test_ai_context.py
git commit -m "feat(ai): 上下文压缩编排 plan（预算窗口、滞回、失败硬裁）"
```

---

### 任务 9：接入 `chat_stream`

**文件：**
- 修改：`server/features/ai/service.py:24`（删 `HISTORY_ROUNDS`）、`:291-296`（删 `_conversation_context`）、`:325-332`（历史与检索）
- 测试：`server/tests/test_ai_conversations.py`（改 1 个既有用例，追加 5 个）

**接口：**
- 消费：任务 8 的 `context.plan`。
- 产出：`chat_stream` 的行为（规格 §2、§5）。`node_answer_stream(question, chunks, uid, history)` 不改。

- [ ] **步骤 1：改既有断言并写失败测试**

`test_chat_continuation_passes_history` 的文档串改为「同会话第二问：消息序列在最终 human 之前带第一问的 human/ai 对；预算内不产生前置消息。」，并把 `assert len(middle) <= 6  # HISTORY_ROUNDS=3 → 历史至多 3 对` 换成：

```python
    assert middle == [("human", "第一问：什么是缓存雪崩"), ("ai", "模拟回答")]
```

在该文件的服务层测试区追加两个辅助函数与五个用例：

```python
def _wipe(uid: str) -> None:
    db.ex("DELETE FROM ai_messages WHERE conversation_id IN (SELECT id FROM ai_conversations WHERE uid=?)", (uid,))
    db.ex("DELETE FROM ai_conversations WHERE uid=?", (uid,))
    db.ex("DELETE FROM ai_usage WHERE uid=?", (uid,))


def _small_budget(monkeypatch, tokens: int) -> None:
    """把历史预算压到很小（设置项下限是 2000，所以不写库，替换 settings.get）。"""
    from core import settings

    real = settings.get
    monkeypatch.setattr(settings, "get", lambda key: tokens if key == "ai.history_budget_tokens" else real(key))


def _seed_long_conversation(uid: str, rounds: int = 4) -> str:
    from tests.test_ai_context import seed_round

    conv_id = repo.create_conversation(uid, "待压缩会话")
    for i in range(rounds):
        seed_round(conv_id, f"q{i}")
    return conv_id


def test_chat_stream_compresses_before_retrieval(monkeypatch):
    """压缩发生在 status(retrieving) 之后、检索之前；事件顺序不变；摘要落库。"""
    from features.ai import context

    order, capture = [], []
    uid = "u-chat-compress"
    conv_id = _seed_long_conversation(uid)
    try:
        _mock_ai(monkeypatch, capture=capture)
        _small_budget(monkeypatch, 200)
        monkeypatch.setattr(context, "node_summarize", lambda *a, **k: order.append("summarize") or "新摘要")
        real_retrieve = service.node_retrieve
        monkeypatch.setattr(service, "node_retrieve", lambda q, k=4: order.append("retrieve") or real_retrieve(q, k))
        evs = list(service.chat_stream("q4" + "x" * 98, uid, conversation_id=conv_id))
        assert [e["type"] for e in evs] == ["status", "status", "answer", "sources", "done"]
        assert evs[0]["phase"] == "retrieving" and order == ["summarize", "retrieve"]
        msgs = capture[0]
        assert msgs[0][0] == "system" and msgs[-1][0] == "human" and "q4" in msgs[-1][1]
        assert msgs[1][0] == "human" and msgs[1][1].endswith("摘要：\n新摘要") and "\n开场问题：q0" in msgs[1][1]
        assert [(role, text[:2]) for role, text in msgs[2:-1]] == [("human", "q3"), ("ai", "yy")]
        assert repo.context_state(conv_id)["summary"] == "新摘要"
    finally:
        _wipe(uid)


def test_chat_stream_real_summarizer_failure_audits_and_still_answers(monkeypatch):
    from features.ai import client
    from tests.test_ai_context import _FakeSummaryModel
    from features.ai.tokens import est_tokens

    uid = "u-chat-sumfail"
    conv_id = _seed_long_conversation(uid)
    try:
        capture = []
        _mock_ai(monkeypatch, capture=capture)
        _small_budget(monkeypatch, 200)
        monkeypatch.setattr(client, "summary_model", lambda: _FakeSummaryModel("", error=RuntimeError("摘要模型超时")))
        evs = list(service.chat_stream("q4" + "x" * 98, uid, conversation_id=conv_id))
        assert "error" not in [e["type"] for e in evs] and evs[-1] == {"type": "done"}
        history = capture[0][1:-1]
        assert sum(est_tokens(text) for _, text in history) <= 200 - 30  # 注入的历史不超预算（30 是标签开销）
        assert repo.context_state(conv_id)["summary"] is None
        assert [int(r["ok"]) for r in db.q("SELECT ok FROM ai_usage WHERE uid=? AND kind='summarize'", (uid,))] == [0]
    finally:
        _wipe(uid)


def test_chat_stream_empty_summary_falls_back_to_hard_trim(monkeypatch):
    from features.ai import client
    from tests.test_ai_context import _FakeSummaryModel

    uid = "u-chat-emptysum"
    conv_id = _seed_long_conversation(uid)
    try:
        capture = []
        _mock_ai(monkeypatch, capture=capture)
        _small_budget(monkeypatch, 200)
        monkeypatch.setattr(client, "summary_model", lambda: _FakeSummaryModel("   "))
        evs = list(service.chat_stream("q4" + "x" * 98, uid, conversation_id=conv_id))
        assert evs[-1] == {"type": "done"} and repo.context_state(conv_id)["summary"] is None
        assert [int(r["ok"]) for r in db.q("SELECT ok FROM ai_usage WHERE uid=? AND kind='summarize'", (uid,))] == [0]
        assert capture[0][1][1].startswith("【此前对话】\n开场问题：q0") and "摘要：" not in capture[0][1][1]
    finally:
        _wipe(uid)


def test_summarize_usage_not_counted_in_daily_quota(monkeypatch):
    from features.ai import client
    from tests.test_ai_context import _FakeSummaryModel

    uid = "u-chat-quota"
    conv_id = _seed_long_conversation(uid)
    try:
        _mock_ai(monkeypatch)
        _small_budget(monkeypatch, 200)
        monkeypatch.setattr(client, "summary_model", lambda: _FakeSummaryModel("新摘要"))
        assert list(service.chat_stream("q4" + "x" * 98, uid, conversation_id=conv_id))[-1] == {"type": "done"}
        summarize = db.q("SELECT ok FROM ai_usage WHERE uid=? AND kind='summarize'", (uid,))
        assert [int(r["ok"]) for r in summarize] == [1]
        assert service._daily_used(uid) == 1  # 只数 chat / draft，summarize 不占日配额
        assert len(service._RATE[uid]) == 1  # 压缩不额外经过限速：本轮只有提问本身的一次计数
    finally:
        _wipe(uid)


def test_chat_stream_disconnect_right_after_retrieving_persists_nothing(monkeypatch):
    uid = "u-chat-disconnect"
    conv_id = _seed_long_conversation(uid)
    try:
        _mock_ai(monkeypatch)
        _small_budget(monkeypatch, 200)
        gen = service.chat_stream("q4" + "x" * 98, uid, conversation_id=conv_id)
        assert next(gen) == {"type": "status", "phase": "retrieving"}
        gen.close()
        assert len(repo.context_state(conv_id)["messages"]) == 8  # 本轮没有落库
        assert db.q("SELECT * FROM ai_usage WHERE uid=?", (uid,)) == []  # 应答尚未开始，没有审计行
    finally:
        _wipe(uid)
```

- [ ] **步骤 2：跑测试确认失败**

运行：`pytest tests/test_ai_conversations.py -q -k "compress or summarizer or empty_summary or daily_quota or disconnect"`
预期：4 个新用例失败（历史仍是最近 3 轮、没有压缩：`compresses_before_retrieval` 里 `order == ["retrieve"]`，其余三个查不到 `summarize` 审计行或历史超预算）。`disconnect` 用例是回归护栏，改动前后都应通过。

- [ ] **步骤 3：接入**

`service.py`：导入改为 `from features.ai import client, context, repo`；删除 `HISTORY_ROUNDS` 与 `_conversation_context`。`chat_stream` 在 325–332 行的一段改成这个顺序：

1. 先 `yield {"type": "status", "phase": "retrieving"}`。
2. `history` 与 `prev_question` 初始为空；带 `conversation_id` 时调 `context.plan(conversation_id, uid)` 取回这两个值。
3. 用 `prev_question` 拼 `query`（规则不变）。
4. 再调 `node_retrieve(query, k=4)`。

其余代码不动。

- [ ] **步骤 4：跑 AI 相关测试确认通过**

运行：`pytest tests/test_ai.py tests/test_ai_stream.py tests/test_ai_conversations.py tests/test_ai_usage.py tests/test_ai_rate.py tests/test_ai_context.py tests/test_ai_tokens.py tests/test_settings.py tests/test_migrations.py -q`
预期：全部通过

- [ ] **步骤 5：跑全量测试与 lint**

删除未跟踪的旧副本 `server/tests/test_ai_stream 2.py`（已获用户同意），然后运行全量测试命令（`<目标>` 取 `tests/`）。
预期：全部通过；`ruff check .` 与 `ruff format --check .` 无输出。

- [ ] **步骤 6：提交**

```bash
git add server/features/ai/service.py server/tests/test_ai_conversations.py
git commit -m "feat(ai): 对话接入 token 预算窗口与滚动摘要，移除固定 3 轮截断"
```

---

### 任务 10：真实链路验收

**文件：** 无代码改动（除非步骤 4 的备选被触发）。临时脚本放 `/tmp`，不进仓库。

**接口：** 消费任务 9 的 `chat_stream` 与任务 4 的 `context_state`。

- [ ] **步骤 1：确认前置**

MySQL 容器在跑；`.env.dev.local` 里 `DEEPSEEK_API_KEY` 已设置（只用 `[ -n "${DEEPSEEK_API_KEY:-}" ]` 判断，不输出值）。

- [ ] **步骤 2：写临时脚本 `/tmp/ai-ctx-accept.py` 并运行**

用项目 venv 与 `.env.dev.local` 运行。脚本直接调 `service.chat_stream(question, uid, conversation_id)`，不走 HTTP。造 24 轮：第 1 轮交代环境（例如「我们是一家支付公司，Java 8 + Spring Boot 单体，MySQL 8 主从，每天约 200 万单，最近网关 502 增多」），中间各轮用 300–500 字的追问，最后一轮问「我最开始说的我们的技术栈和单量是多少？」。每轮结束后打印：轮次、事件类型序列、`ai_usage` 中 `kind='summarize'` 的行（含 `duration_ms`）、`context_state` 的摘要前 80 字与水位线。

- [ ] **步骤 3：核对并记录四项证据**

1. 越过预算的那一轮起出现 `summarize` 审计行且 `ok=1`。
2. 最后一轮的回答里有 Java / Spring、MySQL、200 万单——早期背景经摘要保留。
3. 全程没有 HTTP 4xx——DeepSeek 接受了「前置消息后紧接窗口首条 user 消息」。
4. 估算偏差：脚本对每轮注入的历史求 `est_tokens` 之和，与审计 `prompt_tokens` 比较，偏差 = |实际 − 估算| / 实际。超过 30% 时，在后续提交里调整估算系数并在提交信息里写明调整前后数值。

- [ ] **步骤 4：web 手动确认**

起服务与 web，在 AI 页打开步骤 2 的会话再问一轮触发压缩：确认该轮显示「检索案例库中…」、没有错误气泡、回答正常。393×852 与 1920 两档各截一张图，检查有无文本错位、样式叠加。

- [ ] **步骤 5：备选路径**

若步骤 3 的第 3 项不成立（DeepSeek 拒绝连续两条 human 消息）：先加一个失败测试，再把前置消息并入最后一条 human 消息的开头（规格 §8「实施计划阶段验证」第 1 条的备选），然后重跑步骤 2–4。

- [ ] **步骤 6：把步骤 3、4 的输出与截图路径记入 PR 描述；有代码改动则单独提交**

```bash
git add -A server/features/ai server/tests
git commit -m "fix(ai): 前置消息并入最终提问（DeepSeek 不接受连续 user 消息）"
```
