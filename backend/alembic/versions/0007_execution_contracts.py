"""S0/S1: proposal approval, execution lifecycle, skill contracts, review run status.

Revision ID: 0007_execution_contracts
Revises: 0006_command_audit
"""

import sqlalchemy as sa
from alembic import op

revision = "0007_execution_contracts"
down_revision = "0006_command_audit"
branch_labels = None
depends_on = None


def upgrade():
    # ---- 不可变变更提案：审批绑定连接/文档/参数 hash ----
    op.create_table(
        "alt_change_proposals",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("sys_users.id"), nullable=False),
        sa.Column("connection_id", sa.Uuid(), sa.ForeignKey("alt_connections.id", ondelete="CASCADE"), nullable=False),
        sa.Column("operation_id", sa.String(80), nullable=False),
        sa.Column("command", sa.String(100), nullable=False),
        sa.Column("command_version", sa.String(20), nullable=False, server_default="1.0"),
        sa.Column("document_kind", sa.String(20), nullable=False, server_default=""),
        sa.Column("document_name", sa.String(300), nullable=False, server_default=""),
        sa.Column("document_path", sa.String(1000), nullable=False, server_default=""),
        sa.Column("params", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
        sa.Column("params_hash", sa.String(64), nullable=False),
        sa.Column("before", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
        sa.Column("preview", sa.Text(), nullable=False, server_default=""),
        sa.Column("risk", sa.String(20), nullable=False, server_default="design_state"),
        sa.Column("status", sa.String(20), nullable=False, server_default="awaiting_approval"),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("approved_by_id", sa.Uuid(), sa.ForeignKey("sys_users.id"), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("approved_hash", sa.String(64), nullable=False, server_default=""),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("executed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("audit_id", sa.Uuid(), sa.ForeignKey("alt_command_audits.id"), nullable=True),
        sa.Column("verification", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("operation_id", name="uq_alt_change_proposals_operation"),
    )
    op.create_index("ix_alt_change_proposals_user_id", "alt_change_proposals", ["user_id"])
    op.create_index("ix_alt_change_proposals_connection_id", "alt_change_proposals", ["connection_id"])

    # ---- 审计：全链路 operationId、参数摘要、提案与文档绑定 ----
    op.add_column("alt_command_audits", sa.Column("operation_id", sa.String(80), nullable=True))
    op.add_column("alt_command_audits", sa.Column("params_hash", sa.String(64), nullable=False, server_default=""))
    op.add_column("alt_command_audits", sa.Column("proposal_id", sa.Uuid(), nullable=True))
    op.add_column("alt_command_audits", sa.Column("document_kind", sa.String(20), nullable=False, server_default=""))
    op.add_column("alt_command_audits", sa.Column("document_name", sa.String(300), nullable=False, server_default=""))
    op.add_column("alt_command_audits", sa.Column("attempt", sa.Integer(), nullable=False, server_default="1"))
    op.create_index("ix_alt_command_audits_operation_id", "alt_command_audits", ["operation_id"])

    # ---- 技能任务契约（legacy contract_version=0 保持旧语义） ----
    op.add_column("ai_skills", sa.Column("version", sa.String(20), nullable=False, server_default="1.0.0"))
    op.add_column("ai_skills", sa.Column("contract_version", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("ai_skills", sa.Column("requires_capabilities", sa.JSON(), nullable=False, server_default=sa.text("'[]'::json")))
    op.add_column("ai_skills", sa.Column("requires_freshness", sa.String(30), nullable=False, server_default=""))
    op.add_column("ai_skills", sa.Column("analyzer_ids", sa.JSON(), nullable=False, server_default=sa.text("'[]'::json")))
    op.add_column("ai_skills", sa.Column("output_schema", sa.String(50), nullable=False, server_default=""))
    op.add_column("ai_skills", sa.Column("risk_class", sa.String(20), nullable=False, server_default="read_only"))
    op.add_column("ai_skills", sa.Column("on_missing_data", sa.String(30), nullable=False, server_default="report_insufficient_data"))
    op.add_column("ai_skills", sa.Column("eval_set", sa.String(100), nullable=False, server_default=""))

    # ---- 审查运行状态与来源契约 ----
    op.add_column("fls_review_runs", sa.Column("summary", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")))
    op.add_column("fls_review_runs", sa.Column("data_source", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")))

    # ---- 项目级规则配置（启用/禁用、严重级别覆盖与阈值） ----
    op.add_column("fls_projects", sa.Column("review_config", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")))

    # ---- 原生 ERC/DRC 报告（S2）：绑定快照版本，保留原始文本与能力契约 ----
    op.create_table(
        "fls_native_reports",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("project_id", sa.Uuid(), sa.ForeignKey("fls_projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("sys_users.id"), nullable=False),
        sa.Column("snapshot_version", sa.Integer(), nullable=False),
        sa.Column("report_name", sa.String(300), nullable=False, server_default=""),
        sa.Column("report_kind", sa.String(20), nullable=False, server_default="unknown"),
        sa.Column("design", sa.String(300), nullable=False, server_default=""),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("content", sa.Text(), nullable=False, server_default=""),
        sa.Column("parsed", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
        sa.Column("contract", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
        sa.Column("is_deleted", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_fls_native_reports_project_id", "fls_native_reports", ["project_id"])
    op.create_index("ix_fls_native_reports_is_deleted", "fls_native_reports", ["is_deleted"])

    # ---- 规则豁免（绑定对象/版本/理由/批准人） ----
    op.create_table(
        "fls_review_exemptions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("project_id", sa.Uuid(), sa.ForeignKey("fls_projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("rule_id", sa.String(100), nullable=False),
        sa.Column("object_ref", sa.String(300), nullable=False),
        sa.Column("snapshot_version", sa.Integer(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("approved_by_id", sa.Uuid(), sa.ForeignKey("sys_users.id"), nullable=False),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="active"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("project_id", "rule_id", "object_ref", "snapshot_version",
                            name="uq_fls_review_exemptions_object"),
    )
    op.create_index("ix_fls_review_exemptions_project_id", "fls_review_exemptions", ["project_id"])


def downgrade():
    raise RuntimeError("S0/S1 execution contract downgrade is not supported; restore a verified backup")
