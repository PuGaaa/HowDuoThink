"""AI 会话历史：repo 层直接 import db 造数据；service 层 monkeypatch LangChain（不触网）。

会话按 updated_at 倒序是排序契约，而同一秒内批量创建的 updated_at 并列，
排序相关用例先把 updated_at 拨到分明的过去时刻，保证断言确定。
"""

import json
import os

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import db
import main
from features.ai import repo, service
from tests.conftest import sse_events

_PW = os.environ["ADMIN_PASSWORD"] + "-conv"


def test_create_and_get_owned():
    uid = "u-owner"
    conv_id = repo.create_conversation(uid, "连接池耗尽排查")
    conv = repo.get_conversation(conv_id, uid)
    assert conv is not None
    assert conv["id"] == conv_id
    assert conv["uid"] == uid
    assert conv["title"] == "连接池耗尽排查"
    assert conv["created_at"] and conv["updated_at"]
    # uid 不符视同不存在
    assert repo.get_conversation(conv_id, "u-stranger") is None


def test_list_order_and_fields():
    uid = "u-list"
    first = repo.create_conversation(uid, "最早")
    second = repo.create_conversation(uid, "居中")
    third = repo.create_conversation(uid, "最新")
    # 同秒并列会让倒序不确定：拨成分明的过去时刻
    for cid, ts in [(first, "2026-01-01 00:00:01"), (second, "2026-01-01 00:00:02"), (third, "2026-01-01 00:00:03")]:
        db.ex("UPDATE ai_conversations SET updated_at=? WHERE id=?", (ts, cid))
    rows = repo.list_conversations(uid, 10, 0)
    assert [r["title"] for r in rows] == ["最新", "居中", "最早"]
    assert rows[0]["id"] == third
    # 字段名钉死为 id/title/updatedAt（camelCase 出参）
    assert set(rows[0].keys()) == {"id", "title", "updatedAt"}
    assert rows[0]["updatedAt"] == "2026-01-01 00:00:03"
    # 分页：offset 跳过最新 1 条
    paged = repo.list_conversations(uid, 1, 1)
    assert [r["title"] for r in paged] == ["居中"]


def test_append_and_recent():
    uid = "u-msgs"
    conv_id = repo.create_conversation(uid, "多轮排错")
    msgs = []
    for i in range(8):
        role = "user" if i % 2 == 0 else "assistant"
        msgs.append({"role": role, "content": f"消息{i}", "sources": None if role == "user" else [f"case-{i}-片段"]})
    db.ex("UPDATE ai_conversations SET updated_at='2020-01-01 00:00:00' WHERE id=?", (conv_id,))
    repo.append_messages(conv_id, msgs)
    # 同一事务内 updated_at 被拨回当前
    conv = repo.get_conversation(conv_id, uid)
    assert conv["updated_at"] > "2020-01-01 00:00:00"
    # 最后 6 条按 id 升序返回，sources 已还原
    recent = repo.all_messages(conv_id)[2:]
    assert [m["content"] for m in recent] == [f"消息{i}" for i in range(2, 8)]
    assert [m["role"] for m in recent] == ["user", "assistant", "user", "assistant", "user", "assistant"]
    assert recent[0]["sources"] == []
    assert recent[1]["sources"] == ["case-3-片段"]
    assert recent[-1]["sources"] == ["case-7-片段"]


def test_delete_scoped():
    uid = "u-del"
    conv_id = repo.create_conversation(uid, "要删的会话")
    repo.append_messages(conv_id, [{"role": "user", "content": "接口 500 了", "sources": None}])
    # 他人删除返回 False 且两表不动
    assert repo.delete_conversation(conv_id, "u-stranger") is False
    assert repo.get_conversation(conv_id, uid) is not None
    assert len(db.q("SELECT * FROM ai_messages WHERE conversation_id=?", (conv_id,))) == 1
    # 属主删除返回 True，两表皆空
    assert repo.delete_conversation(conv_id, uid) is True
    assert repo.get_conversation(conv_id, uid) is None
    assert db.q("SELECT * FROM ai_messages WHERE conversation_id=?", (conv_id,)) == []
    assert db.q("SELECT * FROM ai_conversations WHERE id=?", (conv_id,)) == []


def test_prune_keeps_latest():
    uid = "u-prune"
    ids = [repo.create_conversation(uid, f"会话{i}") for i in range(105)]
    for cid in ids[:5]:
        repo.append_messages(cid, [{"role": "user", "content": f"旧消息{cid}", "sources": None}])
    # 最旧 5 个拨回过去，避免与其余 100 个同秒并列
    for cid in ids[:5]:
        db.ex("UPDATE ai_conversations SET updated_at='2020-01-01 00:00:00' WHERE id=?", (cid,))
    repo.prune_conversations(uid, 100)
    assert repo.count_conversations(uid) == 100
    remaining = {r["id"] for r in repo.list_conversations(uid, 500, 0)}
    assert not (set(ids[:5]) & remaining)
    assert set(ids[5:]) <= remaining
    # 被裁剪会话的消息同事务连删
    for cid in ids[:5]:
        assert db.q("SELECT * FROM ai_messages WHERE conversation_id=?", (cid,)) == []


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


# ────────────── service 层：chat_stream 接入会话历史（LangChain 调用 monkeypatch，不触网） ──────────────


class _FakeEmbed:
    model = "fake-embed"

    def embed_query(self, q: str) -> list[float]:
        return [1.0, 0.0]


def _mock_ai(monkeypatch, capture: list | None = None, error: Exception | None = None) -> None:
    """patch service.client 四件套；capture 收集 reasoner_stream() 的 messages，error 注入流中失败。

    假适配器与 tests/test_ai_stream.py 的 _FakeReasonerStream 同形状：单块 answer 增量 + 末包 usage。
    """
    from features.ai import client
    from tests.test_ai_stream import _ans, _FakeReasonerStream, _usage

    monkeypatch.setattr(client, "available", lambda: True)
    monkeypatch.setattr(
        client, "reasoner_stream", _FakeReasonerStream([_ans("模拟回答"), _usage(1, 1)], capture, error)
    )
    monkeypatch.setattr(client, "embed_available", lambda: True)
    monkeypatch.setattr(client, "embeddings_model", lambda: _FakeEmbed())


def _conv_id(evs: list[dict]) -> str:
    """从事件流取 conversationId（sources 事件承载）。"""
    return next(e for e in evs if e["type"] == "sources")["conversationId"]


def test_chat_creates_conversation(monkeypatch):
    """无 id 提问：创建会话，sources 事件带 conversationId；落 user+assistant 两条，标题取问题前 30 字。"""
    _mock_ai(monkeypatch)
    uid = "u-svc-create"
    question = "连接池耗尽导致接口大面积超时应该怎么排查，请给出可执行的检查单"
    evs = list(service.chat_stream(question, uid))
    conv_id = _conv_id(evs)
    conv = repo.get_conversation(conv_id, uid)
    assert conv is not None
    assert conv["title"] == question[:30]
    msgs = repo.all_messages(conv_id)
    assert [(m["role"], m["content"]) for m in msgs] == [("user", question), ("assistant", "模拟回答")]
    assert msgs[1]["sources"] == []


def test_chat_continuation_passes_history(monkeypatch):
    """同会话第二问：消息序列在最终 human 之前带第一问的 human/ai 对；预算内不产生前置消息。"""
    captured: list[list] = []
    _mock_ai(monkeypatch, capture=captured)
    uid = "u-svc-hist"
    evs1 = list(service.chat_stream("第一问：什么是缓存雪崩", uid))
    evs2 = list(service.chat_stream("第二问：怎么预防雪崩", uid, conversation_id=_conv_id(evs1)))
    assert "".join(e["text"] for e in evs2 if e["type"] == "answer") == "模拟回答"
    assert len(captured) == 2
    msgs = captured[1]
    assert msgs[0][0] == "system"
    assert msgs[-1][0] == "human" and "第二问" in msgs[-1][1]
    middle = msgs[1:-1]
    assert middle == [("human", "第一问：什么是缓存雪崩"), ("ai", "模拟回答")]
    assert ("human", "第一问：什么是缓存雪崩") in middle
    assert ("ai", "模拟回答") in middle


def test_chat_retrieval_query_concatenates_prev(monkeypatch):
    """同会话第二问：检索词 = 上一问 + 当前问；首问仍只用当前问。"""
    queries: list[str] = []

    def fake_retrieve(q, k=4):
        queries.append(q)
        return []

    _mock_ai(monkeypatch)
    monkeypatch.setattr(service, "node_retrieve", fake_retrieve)
    uid = "u-svc-query"
    evs1 = list(service.chat_stream("什么是缓存雪崩", uid))
    list(service.chat_stream("怎么预防雪崩", uid, conversation_id=_conv_id(evs1)))
    assert queries[0] == "什么是缓存雪崩"
    assert "什么是缓存雪崩" in queries[1] and "怎么预防雪崩" in queries[1]


def test_chat_foreign_conversation_404(monkeypatch):
    """B 用户拿 A 的 conversationId 提问 → chat_validate 404，B 不产生新会话，A 会话完好。"""
    _mock_ai(monkeypatch)
    uid_a, uid_b = "u-svc-a", "u-svc-b"
    evs = list(service.chat_stream("A 的问题", uid_a))
    conv_id = _conv_id(evs)
    with pytest.raises(HTTPException) as ei:
        service.chat_validate("B 借会话提问", uid_b, conv_id)
    assert ei.value.status_code == 404
    assert repo.count_conversations(uid_b) == 0
    assert repo.get_conversation(conv_id, uid_a) is not None


def test_chat_model_failure_leaves_no_trace(monkeypatch):
    """模型流中途失败：error 事件固定文案（不泄露异常细节），该 uid 不产生任何会话。"""
    _mock_ai(monkeypatch, error=RuntimeError("网络中断"))
    uid = "u-svc-fail"
    evs = list(service.chat_stream("这个问题会失败", uid))
    err = next(e for e in evs if e["type"] == "error")
    assert err["error"] == "服务暂时不可用，请稍后再试"
    assert "RuntimeError" not in json.dumps(evs, ensure_ascii=False)
    assert err["aiAvailable"] is True
    assert repo.count_conversations(uid) == 0


def test_prune_on_chat(monkeypatch):
    """已有 100 个会话时提问：创建新会话后淘汰最旧，总数仍 100 且新会话存活。"""
    _mock_ai(monkeypatch)
    uid = "u-svc-prune"
    ids = {repo.create_conversation(uid, f"旧会话{i}") for i in range(100)}
    # 旧会话整体拨回过去，避免与本次提问产生的会话同秒并列导致淘汰不确定
    db.ex("UPDATE ai_conversations SET updated_at='2020-01-01 00:00:00' WHERE uid=?", (uid,))
    evs = list(service.chat_stream("触发淘汰的提问", uid))
    assert repo.count_conversations(uid) == 100
    remaining = {row["id"] for row in repo.list_conversations(uid, 500, 0)}
    assert _conv_id(evs) in remaining
    assert len(remaining & ids) == 99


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


def test_chat_stream_compresses_before_retrieval(monkeypatch) -> None:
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


def test_chat_stream_real_summarizer_failure_audits_and_still_answers(monkeypatch) -> None:
    from features.ai import client
    from features.ai.tokens import est_tokens
    from tests.test_ai_context import _FakeSummaryModel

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


def test_chat_stream_empty_summary_falls_back_to_hard_trim(monkeypatch) -> None:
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


def test_summarize_usage_not_counted_in_daily_quota(monkeypatch) -> None:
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


def test_chat_stream_disconnect_right_after_retrieving_persists_nothing(monkeypatch) -> None:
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


# ────────────── HTTP 层：会话列表/详情/删除（TestClient，登录后走真实路由） ──────────────


def _make_user(login_name: str) -> None:
    from core import security

    db.ex(
        "INSERT INTO users(id, login, name, role, password_hash) VALUES(?,?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET role=excluded.role, password_hash=excluded.password_hash",
        (f"pw-{login_name}", login_name, login_name, "user", security.hash_password(_PW)),
    )


def _login(c: TestClient, login_name: str) -> None:
    r = c.post("/api/auth/login", json={"login": login_name, "password": _PW})
    assert r.status_code == 200, r.text


def _http_conv_id(resp) -> str:
    """HTTP SSE 响应 → conversationId（sources 帧承载；等价旧 r.json()["conversationId"]）。"""
    return next(d for e, d in sse_events(resp) if e == "sources")["conversationId"]


def test_http_list_pagination_cap(monkeypatch):
    """列表接口：默认 limit=20、出 items/total；limit>50 / limit<1 / offset<0 → 422。"""
    _mock_ai(monkeypatch)
    _make_user("u-http-list")
    uid = "pw-u-http-list"
    c = TestClient(main.app)
    _login(c, "u-http-list")
    r = c.post("/api/ai/chat", json={"question": "连接池耗尽导致接口大面积超时应该怎么排查"})
    assert r.status_code == 200, r.text
    conv_id = _http_conv_id(r)
    # 再补 20 个会话凑成 21 个；补的拨回过去，保证新提问的会话排最前（排序契约确定性）
    for i in range(20):
        repo.create_conversation(uid, f"补充会话{i}")
    db.ex("UPDATE ai_conversations SET updated_at='2026-01-01 00:00:00' WHERE uid=? AND id<>?", (uid, conv_id))

    d = c.get("/api/ai/conversations").json()
    assert d["total"] == 21
    assert len(d["items"]) == 20  # 默认 limit=20
    assert d["items"][0]["id"] == conv_id
    # 列表出参字段名钉死 id/title/updatedAt（camelCase）
    assert set(d["items"][0].keys()) == {"id", "title", "updatedAt"}

    # 分页边界：51 超上限、0 低于下限、offset 为负 → 422；合法分页正常
    assert c.get("/api/ai/conversations", params={"limit": 51}).status_code == 422
    assert c.get("/api/ai/conversations", params={"limit": 0}).status_code == 422
    assert c.get("/api/ai/conversations", params={"offset": -1}).status_code == 422
    r = c.get("/api/ai/conversations", params={"limit": 1, "offset": 1})
    assert r.status_code == 200
    assert [i["id"] for i in r.json()["items"]] == [d["items"][1]["id"]]


def test_http_detail_and_delete_flow(monkeypatch):
    """提问 → 列表含该会话 → 详情出 messages 结构（camelCase createdAt）→ DELETE → 详情 404。"""
    _mock_ai(monkeypatch)
    _make_user("u-http-flow")
    uid = "pw-u-http-flow"
    c = TestClient(main.app)
    _login(c, "u-http-flow")
    r = c.post("/api/ai/chat", json={"question": "缓存雪崩怎么预防"})
    assert r.status_code == 200, r.text
    conv_id = _http_conv_id(r)

    assert conv_id in [i["id"] for i in c.get("/api/ai/conversations").json()["items"]]

    r = c.get(f"/api/ai/conversations/{conv_id}")
    assert r.status_code == 200
    d = r.json()
    assert d["id"] == conv_id
    assert d["title"] == "缓存雪崩怎么预防"
    assert d["createdAt"] and d["updatedAt"]
    msgs = d["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    assert msgs[0]["content"] == "缓存雪崩怎么预防"
    assert msgs[1]["content"] == "模拟回答"
    assert msgs[0]["sources"] == []
    for m in msgs:
        assert m["createdAt"]
    # 消息出参字段名钉死 role/content/sources/createdAt
    assert set(msgs[0].keys()) == {"role", "content", "sources", "createdAt"}

    assert c.delete(f"/api/ai/conversations/{conv_id}").json() == {"ok": True}
    assert c.get(f"/api/ai/conversations/{conv_id}").status_code == 404
    assert conv_id not in [i["id"] for i in c.get("/api/ai/conversations").json()["items"]]
    assert repo.count_conversations(uid) == 0


def test_http_foreign_detail_404(monkeypatch):
    """他人会话：详情/删除一律 404，本人不受影响，对方不产生会话。"""
    _mock_ai(monkeypatch)
    _make_user("u-http-a")
    _make_user("u-http-b")
    ca = TestClient(main.app)
    _login(ca, "u-http-a")
    cb = TestClient(main.app)
    _login(cb, "u-http-b")
    conv_id = _http_conv_id(ca.post("/api/ai/chat", json={"question": "A 的第一个问题足够长"}))

    assert cb.get(f"/api/ai/conversations/{conv_id}").status_code == 404
    assert cb.delete(f"/api/ai/conversations/{conv_id}").status_code == 404
    # A 的会话完好；B 名下仍无任何会话
    assert ca.get(f"/api/ai/conversations/{conv_id}").status_code == 200
    assert cb.get("/api/ai/conversations").json()["total"] == 0


def test_http_detail_returns_all_messages():
    """详情返回会话全部消息：8 条（超出 chat 注入的 3 轮=6 条历史窗口）全量按序在列且每条带 createdAt。"""
    _make_user("u-http-full")
    c = TestClient(main.app)
    _login(c, "u-http-full")
    conv_id = repo.create_conversation("pw-u-http-full", "全量消息会话")
    msgs = [
        {
            "role": "user" if i % 2 == 0 else "assistant",
            "content": f"消息{i}",
            "sources": None if i % 2 == 0 else [{"caseId": f"c{i}", "title": f"案例{i}"}],
        }
        for i in range(8)
    ]
    repo.append_messages(conv_id, msgs)

    d = c.get(f"/api/ai/conversations/{conv_id}").json()
    assert [m["content"] for m in d["messages"]] == [f"消息{i}" for i in range(8)]
    assert [m["role"] for m in d["messages"]] == ["user", "assistant"] * 4
    assert d["messages"][1]["sources"] == [{"caseId": "c1", "title": "案例1"}]
    for m in d["messages"]:
        assert m["createdAt"]
