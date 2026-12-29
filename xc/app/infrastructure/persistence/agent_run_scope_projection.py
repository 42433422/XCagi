"""Stream one transaction's task identities without retaining authorization across reads."""

from __future__ import annotations

import json

from sqlalchemy import case, func, or_, text

_TENANT = "$.metadata.runtime_context.tenant_id"
_MOD = "$.metadata.runtime_context._mod_authorization.mod_id"


def postgres_text_ids(ids):
    # Unencodable JSON scalar identities stay on the legacy path.
    return [s for s in sorted(ids) if "\x00" not in s and not any("\ud800" <= c <= "\udfff" for c in s)]


def _sqlite_identity_candidates(column, path: str, expected: str):
    # Only reject definite mismatches in SQL. The mapper compares uncommon
    # non-string identities using the same conversion as existing task records.
    return case(
        (
            func.json_valid(column) == 1,
            or_(
                func.coalesce(func.json_extract(column, path), "") == expected,
                func.json_type(column, path).not_in(("text", "null")),
            ),
        ),
        else_=True,
    )


def identity_rows(db, user, legacy_identity, *, task_ids=None, tenant=None, limit=None):
    from app.db.models.agent import TASK_ID_PATH, sqlite_task_candidates
    from app.db.models.agent import AgentRunRecord as Run

    payload = Run.payload_json
    query = db.query(Run.run_id)
    if user is not None:
        query = query.filter(Run.user_id == str(user))
    if limit is not None:
        query = query.order_by(Run.updated_at.desc())
    dialect = db.get_bind().dialect.name
    if dialect == "sqlite":
        valid = func.json_valid(payload) == 1
        paths = (TASK_ID_PATH, _TENANT) if limit else (TASK_ID_PATH, _TENANT, "$.user_id", _MOD)
        projected = func.json_extract(payload, *paths)
        if task_ids is not None:
            query = query.filter(sqlite_task_candidates(task_ids))
        if tenant is not None:
            query = query.filter(_sqlite_identity_candidates(payload, _TENANT, tenant))
        elif limit:
            query = query.limit(limit)
        rows = query.add_columns(
            case((valid, projected)), case((valid, None), else_=payload).label("payload_json")
        )
    elif dialect == "postgresql":
        # Materialize once. Keep non-string identifiers on the original mapper:
        # JSONB decimal spelling and textual booleans differ from Python.
        ids = task_ids if task_ids is not None else ({tenant} if tenant is not None else None)
        params = {"uid": str(user or ""), "all_users": user is None, "recent": bool(limit),
                  "ids": postgres_text_ids(ids) if ids is not None else None}
        sql = """
            WITH parsed AS MATERIALIZED (
                SELECT run_id, updated_at, payload_json,
                       CASE WHEN pg_input_is_valid(payload_json, 'jsonb')
                            THEN payload_json::jsonb END AS doc
                FROM agent_runs WHERE (:all_users OR user_id = :uid)
            ), fields AS (
                SELECT *, doc #> '{metadata,task_context,task_id}' AS task,
                       doc #> '{metadata,runtime_context,tenant_id}' AS tenant,
                       CASE WHEN NOT :recent THEN doc -> 'user_id' END AS owner,
                       CASE WHEN NOT :recent THEN doc #> '{metadata,runtime_context,_mod_authorization,mod_id}' END AS module
                FROM parsed
            )
            SELECT run_id, CASE WHEN doc IS NULL OR jsonb_typeof(task) NOT IN ('string','null')
                       OR jsonb_typeof(tenant) NOT IN ('string','null')
                       OR jsonb_typeof(owner) NOT IN ('string','null')
                       OR jsonb_typeof(module) NOT IN ('string','null')
                    THEN payload_json END AS payload_json,
                   task #>> '{}', tenant #>> '{}', owner #>> '{}', module #>> '{}'
            FROM fields WHERE CAST(:ids AS text[]) IS NULL OR
                jsonb_typeof(CASE WHEN :recent THEN tenant ELSE task END) IS DISTINCT FROM 'string'
                OR (CASE WHEN :recent THEN tenant ELSE task END) #>> '{}' = ANY(CAST(:ids AS text[]))
        """
        if limit:
            sql += " ORDER BY updated_at DESC"
        rows = db.execute(text(sql), params)
    else:
        rows = query.add_columns(payload)
    for row in rows.yield_per(100):
        if row.payload_json is not None:
            if (identity := legacy_identity(row)) is not None:
                yield identity
        else:
            task, tenant_id, *scope = json.loads(row[1]) if dialect == "sqlite" else row[2:]
            user_id, mod = scope or ("", "")
            yield row[0], str(task or ""), str(tenant_id or ""), str(user_id or ""), str(mod or "")
