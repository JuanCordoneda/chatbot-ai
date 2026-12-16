"""Seleccion de perfiles para el agente automatico.

Revision ID: 0027_auto_agente_perfiles
Revises: 0026_auto_agente
Create Date: 2026-12-16
"""
from alembic import op
import sqlalchemy as sa


revision = "0027_auto_agente_perfiles"
down_revision = "0026_auto_agente"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("auto_agentes", sa.Column("perfiles_ig", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("auto_agentes", "perfiles_ig")
