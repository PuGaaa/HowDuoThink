"""AI 会话上下文预算：会话表增加滚动摘要与水位线两列。"""

import sqlalchemy as sa

from alembic import op

revision = "0014_ai_conversation_summary"
down_revision = "0013_ai_conversations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("ai_conversations", sa.Column("summary", sa.Text(), nullable=True))
    op.add_column("ai_conversations", sa.Column("summary_upto_id", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("ai_conversations", "summary_upto_id")
    op.drop_column("ai_conversations", "summary")
