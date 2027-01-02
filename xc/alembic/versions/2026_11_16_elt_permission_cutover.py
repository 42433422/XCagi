"""Persist leftover etl.* permission codes as elt.*; do not alias at runtime.

Revision identifiers are new. Historical revisions that already renamed tables
or some permission rows are left unchanged. This upgrade is idempotent and
merges a leftover etl.* row into an existing elt.* row when both are present.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic.script import ScriptDirectory

from alembic import op

revision = "2026_11_16_elt_permission_cutover"
down_revision = "2026_11_16_merge_persona_delivery"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "permissions" not in tables:
        return
    columns = {column["name"] for column in inspector.get_columns("permissions")}
    if "code" not in columns:
        return
    # Capture the old and canonical IDs in one query, keeping the existing canonical row.
    pairs = bind.execute(sa.text(
        "SELECT old.id, target.id FROM permissions old LEFT JOIN permissions target "
        "ON target.code = 'elt.' || substr(old.code, 5) WHERE old.code LIKE 'etl.%'"
    )).all()
    for old, target in pairs:
        ids = {"old": old, "target": target}
        if target is None:
            module = ", module = CASE WHEN module = 'etl' THEN 'elt' ELSE module END" if "module" in columns else ""
            bind.execute(sa.text("UPDATE permissions SET code = 'elt.' || substr(code, 5)" + module + " WHERE id = :old"), ids)
            continue
        if "role_permissions" in tables:
            bind.execute(sa.text(
                "DELETE FROM role_permissions WHERE permission_id = :old AND role_id IN "
                "(SELECT role_id FROM role_permissions WHERE permission_id = :target)"
            ), ids)
            bind.execute(sa.text("UPDATE role_permissions SET permission_id = :target WHERE permission_id = :old"), ids)
        bind.execute(sa.text("DELETE FROM permissions WHERE id = :old"), ids)
    leftover = bind.execute(sa.text("SELECT code FROM permissions WHERE code LIKE 'etl.%'")).first()
    if leftover:
        raise RuntimeError(f"权限升级未完成，仍有历史 etl.* 权限码：{leftover[0]}。请修复后重新执行 alembic upgrade。")


def _run_rows_table(inspector) -> str | None:
    names = set(inspector.get_table_names())
    return next((t for t in ("elt_run_rows", "etl_run_rows") if t in names), None)


def downgrade() -> None:
    """Keep elt.* permission codes. Still refuse a lossy or partial delivery downgrade."""
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    table = _run_rows_table(inspector)
    if table is not None:
        columns = {column["name"] for column in inspector.get_columns(table)}
        if (
            "source_slice" in columns
            and connection.execute(
                sa.text(
                    f"SELECT 1 FROM {table} WHERE source_slice != 0 OR source_slice IS NULL LIMIT 1"
                )
            ).first()
        ):
            raise RuntimeError(
                "Cannot downgrade delivery histories without losing ELT slice provenance"
            )
    context = op.get_context()
    script = ScriptDirectory.from_config(context.config)
    safe = {
        revision.revision for revision in script.walk_revisions(head="2026_11_11_agent_permissions")
    }
    if context.opts.get("destination_rev") not in safe | {"base"}:
        raise RuntimeError(
            "Cannot partially downgrade merged delivery histories; use a common ancestor"
        )
