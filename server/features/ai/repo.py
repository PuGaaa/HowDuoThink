"""AI 排错会话历史的数据访问层：ai_conversations / ai_messages。

SQL 全部写 SQLite 方言（? 占位、datetime('now')），由 core/db._translate 统一翻译，
本模块不感知引擎；sources JSON 列经 db.jdump/jload 序列化。
出参字段名按 Web 端契约钉死：列表出参为 camelCase（updatedAt），会话详情为
id/uid/title/created_at/updated_at。
"""

import uuid

import db

_LIST_SQL_LIMIT = 1_000_000  # OFFSET 无界保留的占位上限：两引擎均可绑定的安全大数


def create_conversation(uid: str, title: str) -> str:
    conv_id = uuid.uuid4().hex
    db.ex(
        "INSERT INTO ai_conversations(id, uid, title) VALUES(?, ?, ?)",
        (conv_id, uid, title),
    )
    return conv_id


def get_conversation(conv_id: str, uid: str) -> dict | None:
    rows = db.q(
        "SELECT id, uid, title, created_at, updated_at FROM ai_conversations WHERE id=? AND uid=?",
        (conv_id, uid),
    )
    return rows[0] if rows else None


def list_conversations(uid: str, limit: int, offset: int) -> list[dict]:
    rows = db.q(
        "SELECT id, title, updated_at FROM ai_conversations WHERE uid=? ORDER BY updated_at DESC LIMIT ? OFFSET ?",
        (uid, limit, offset),
    )
    return [{"id": r["id"], "title": r["title"], "updatedAt": r["updated_at"]} for r in rows]


def delete_conversation(conv_id: str, uid: str) -> bool:
    with db.tx() as conn:
        owned = conn.execute("SELECT id FROM ai_conversations WHERE id=? AND uid=?", (conv_id, uid)).fetchall()
        if not owned:
            return False
        conn.execute("DELETE FROM ai_messages WHERE conversation_id=?", (conv_id,))
        conn.execute("DELETE FROM ai_conversations WHERE id=?", (conv_id,))
    return True


def append_messages(conv_id: str, msgs: list[dict]) -> None:
    """追加一轮消息（元素 {role, content, sources}），同事务把会话 updated_at 拨到当前。"""
    with db.tx() as conn:
        for m in msgs:
            sources = m.get("sources")
            conn.execute(
                "INSERT INTO ai_messages(conversation_id, role, content, sources) VALUES(?, ?, ?, ?)",
                (conv_id, m["role"], m["content"], db.jdump(sources) if sources is not None else None),
            )
        conn.execute(
            "UPDATE ai_conversations SET updated_at=datetime('now') WHERE id=?",
            (conv_id,),
        )


def all_messages(conv_id: str) -> list[dict]:
    """会话全部消息（详情用）：按 id 升序，sources 经 jload 还原，created_at 保持 snake_case（camelCase 组装归 service）。"""
    rows = db.q(
        "SELECT role, content, sources, created_at FROM ai_messages WHERE conversation_id=? ORDER BY id ASC",
        (conv_id,),
    )
    return [
        {
            "role": r["role"],
            "content": r["content"],
            "sources": db.jload(r["sources"], []),
            "created_at": r["created_at"],
        }
        for r in rows
    ]


def context_state(conv_id: str) -> dict:
    """会话上下文状态（压缩窗口的输入）：滚动摘要 + 摘要水位线之后的全部消息（id 升序）。

    会话不存在时返回三个空值（summary=None / summary_upto_id=None / messages=[]）。
    """
    convs = db.q("SELECT summary, summary_upto_id FROM ai_conversations WHERE id=?", (conv_id,))
    msgs = db.q("SELECT id, role, content FROM ai_messages WHERE conversation_id=? ORDER BY id ASC", (conv_id,))
    if not convs:
        return {"summary": None, "summary_upto_id": None, "messages": []}
    return {
        "summary": convs[0]["summary"],
        "summary_upto_id": convs[0]["summary_upto_id"],
        "messages": [{"id": r["id"], "role": r["role"], "content": r["content"]} for r in msgs],
    }


def save_summary(conv_id: str, summary: str, upto_id: int) -> None:
    """落滚动摘要与水位线；压缩不是对话活动，不更新 updated_at（不影响会话排序）。"""
    db.ex("UPDATE ai_conversations SET summary=?, summary_upto_id=? WHERE id=?", (summary, upto_id, conv_id))


def count_conversations(uid: str) -> int:
    rows = db.q("SELECT COUNT(*) AS n FROM ai_conversations WHERE uid=?", (uid,))
    return int(rows[0]["n"])


def prune_conversations(uid: str, keep: int) -> None:
    """保留 updated_at 最新的 keep 个会话，其余连同消息同事务删除。"""
    with db.tx() as conn:
        stale = conn.execute(
            "SELECT id FROM ai_conversations WHERE uid=? ORDER BY updated_at DESC LIMIT ? OFFSET ?",
            (uid, _LIST_SQL_LIMIT, keep),
        ).fetchall()
        if not stale:
            return
        ids = [r["id"] for r in stale]
        marks = ",".join("?" * len(ids))
        conn.execute(f"DELETE FROM ai_messages WHERE conversation_id IN ({marks})", tuple(ids))
        conn.execute(f"DELETE FROM ai_conversations WHERE id IN ({marks})", tuple(ids))
