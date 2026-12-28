"""Upgrade existing catalogs without overwriting installed categories."""

from alembic import op
from modstore_server.db.alembic_bootstrap import upgrade_catalog_category_20261227

revision = "20261227_catalog_category"
down_revision = "20261216_unified_models"


def upgrade() -> None:
    upgrade_catalog_category_20261227(op.get_bind())


def downgrade() -> None:
    raise RuntimeError("refusing to drop existing catalog categories")
