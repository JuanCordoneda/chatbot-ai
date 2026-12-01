"""Agente automático: tablas auto_agentes y auto_posts

El agente mira los perfiles de los clientes de una cuenta y, cuando sale un
post nuevo, genera los comentarios, arma las órdenes y le pide el OK al
vendedor por Telegram (si no contesta a tiempo, manda o descarta según su
configuración).

Vuelve a aparecer una contraseña del CRM en la base (`crm_password_enc`), que
la 0021 había sacado: sin ella no hay forma de mandar sin el vendedor logueado.
Solo se guarda para las cuentas que prenden el agente y se borra al apagarlo.

Revision ID: 0026_auto_agente
Revises: 0025_ig_sessions
Create Date: 2026-12-01
"""
from alembic import op
import sqlalchemy as sa

revision = "0026_auto_agente"
down_revision = "0025_ig_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "auto_agentes",
        sa.Column("account_id", sa.Integer(),
                  sa.ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("activo", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("crm_password_enc", sa.Text(), nullable=True),
        sa.Column("tg_chat_id", sa.String(40), nullable=True),
        sa.Column("tg_codigo", sa.String(40), nullable=True),
        sa.Column("espera_min", sa.Integer(), nullable=False, server_default="20"),
        sa.Column("si_no_contesta", sa.String(20), nullable=False, server_default="mandar"),
        sa.Column("tope_diario_usd", sa.Float(), nullable=True),
        sa.Column("activado_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ultimo_ciclo_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ultimo_error", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
    )
    op.create_table(
        "auto_posts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("account_id", sa.Integer(),
                  sa.ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("client_ig_username", sa.String(100), nullable=False),
        sa.Column("shortcode", sa.String(40), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("es_video", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("taken_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("estado", sa.String(20), nullable=False, server_default="generando"),
        sa.Column("token", sa.String(64), nullable=True, unique=True),
        sa.Column("comentarios", sa.JSON(), nullable=True),
        sa.Column("meta", sa.JSON(), nullable=True),
        sa.Column("ordenes", sa.JSON(), nullable=True),
        sa.Column("costo", sa.Float(), nullable=True),
        sa.Column("vence_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decidido_por", sa.String(40), nullable=False, server_default=""),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column("resultado", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("enviado_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("account_id", "shortcode", name="uq_auto_post"),
    )
    op.create_index("ix_auto_posts_account_id", "auto_posts", ["account_id"])
    op.create_index("ix_auto_posts_estado", "auto_posts", ["estado"])
    op.create_index("ix_auto_posts_vence_at", "auto_posts", ["vence_at"])
    op.create_index("ix_auto_posts_created_at", "auto_posts", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_auto_posts_created_at", table_name="auto_posts")
    op.drop_index("ix_auto_posts_vence_at", table_name="auto_posts")
    op.drop_index("ix_auto_posts_estado", table_name="auto_posts")
    op.drop_index("ix_auto_posts_account_id", table_name="auto_posts")
    op.drop_table("auto_posts")
    op.drop_table("auto_agentes")
