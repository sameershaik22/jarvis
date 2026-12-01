"""Add research_task_leads association table for non-destructive multi-task isolation

Revision ID: 0002_research_task_leads
Revises: 0001_initial_schema
Create Date: 2026-12-01
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0002_research_task_leads"
down_revision: Union[str, None] = "0001_initial_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "research_task_leads",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("agency_id", sa.String(length=64), nullable=False, server_default="default"),
        sa.Column("research_task_id", sa.Integer(), nullable=False),
        sa.Column("linkedin_post_id", sa.Integer(), nullable=False),
        sa.Column("podcast_id", sa.Integer(), nullable=True),
        sa.Column("lead_stage", sa.String(length=64), nullable=False, server_default="Discovered"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["linkedin_post_id"], ["linkedin_posts.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["podcast_id"], ["podcasts.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["research_task_id"], ["research_tasks.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("research_task_id", "linkedin_post_id", name="uq_task_leads_task_post"),
    )
    op.create_index("ix_research_task_leads_agency_id", "research_task_leads", ["agency_id"])
    op.create_index("ix_research_task_leads_research_task_id", "research_task_leads", ["research_task_id"])
    op.create_index("ix_research_task_leads_linkedin_post_id", "research_task_leads", ["linkedin_post_id"])
    op.create_index("ix_research_task_leads_podcast_id", "research_task_leads", ["podcast_id"])


def downgrade() -> None:
    op.drop_index("ix_research_task_leads_podcast_id", table_name="research_task_leads")
    op.drop_index("ix_research_task_leads_linkedin_post_id", table_name="research_task_leads")
    op.drop_index("ix_research_task_leads_research_task_id", table_name="research_task_leads")
    op.drop_index("ix_research_task_leads_agency_id", table_name="research_task_leads")
    op.drop_table("research_task_leads")
