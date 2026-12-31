"""Actual isolated SQLite rows and exact-principal restrictions."""
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.application.tools.mcp.input_grants import (
    TOOL_ID,
    InputGrantConflict,
    InputOwner,
    read_grant,
    stored_input_allowed,
    write_grant,
)
from app.db.models.ai import UserPreference
from app.db.models.ai_employee import AiEmployeeProfile


def test_owner_employee_action_binding_revocation_and_reopen(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'grants.sqlite3'}")
    UserPreference.__table__.create(engine)
    AiEmployeeProfile.__table__.create(engine)
    owner = InputOwner(1, 11, 101)
    wrong = [InputOwner(2, 11, 101), InputOwner(1, 12, 101), InputOwner(1, 11, 102)]

    def allows(db, who=owner, employee="employee-a", action="search_x"):
        return stored_input_allowed(db, who, employee_id=employee, tool_id=TOOL_ID, action=action)

    with Session(engine) as db:
        db.add_all([
            AiEmployeeProfile(employee_id="employee-a", user_id=101, owner_user_id=1),
            AiEmployeeProfile(employee_id="employee-b", user_id=102, owner_user_id=2),
        ])
        db.commit()
        assert not allows(db)
        with pytest.raises(ValueError):
            write_grant(db, owner, expected_revision=0, active=True, employee_id="employee-b")
        assert write_grant(db, owner, expected_revision=0, active=True, employee_id="employee-a").revision == 1
        db.commit()
    with Session(engine) as db:
        assert allows(db)
        assert allows(db, action="query_docs_filesystem_x")
        assert not allows(db, employee="")
        assert not allows(db, employee="employee-b")
        assert not allows(db, action="send_message")
        assert not any(allows(db, who=who) for who in wrong)
        with pytest.raises(InputGrantConflict):
            write_grant(db, owner, expected_revision=0, active=False, employee_id="")
        write_grant(db, owner, expected_revision=1, active=False, employee_id="")
        db.rollback()
    with Session(engine) as db:
        assert allows(db)
        write_grant(db, owner, expected_revision=1, active=False, employee_id="")
        db.commit()
    with Session(engine) as db:
        assert read_grant(db, owner).revision == 2
        assert not allows(db)
        write_grant(db, owner, expected_revision=2, active=True, employee_id="")
        db.commit()
    with Session(engine) as db:
        assert not allows(db)
        assert allows(db, employee="")
    engine.dispose()


def test_real_sealed_market_session_revalidation_and_revocation(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from sqlalchemy.orm import sessionmaker

    from app import db as host_db
    from app.application.tools.mcp.input_grants import live_input_allowed, live_input_owner
    from app.db.db_base import Base
    from app.db.models.user import Session as UserSession
    from app.db.models.user import User
    from app.infrastructure.auth.agent_mod_scope import bind_agent_actor_scope

    engine = create_engine(f"sqlite:///{tmp_path / 'host-grants.sqlite3'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(host_db, "HostSessionLocal", factory)
    monkeypatch.setattr("app.db.session.SessionLocal", factory)
    monkeypatch.setattr("app.node_role.company_platform_host", lambda: True)
    monkeypatch.setattr("app.node_role.passive_node_enabled", lambda: False)
    from importlib import import_module

    monkeypatch.setattr(import_module("app.application.desktop_admin_gate"), "is_desktop_runtime", lambda: False)
    monkeypatch.setenv("SECRET_KEY", "synthetic-isolated-binding-key-only")
    with factory.begin() as db:
        db.add(User(id=1, username="fixture-owner", password="unused", role="admin",
                    tier="admin", market_user_id=11))
        db.add(User(id=2, username="fixture-other", password="unused", role="admin",
                    tier="admin", market_user_id=12))
        db.flush()
        for user_id, market_id, sid in [(1, 11, "fixture-owner-session"), (2, 12, "fixture-other-session")]:
            db.add(UserSession(user_id=user_id, session_id=sid, account_kind="admin",
                               market_is_admin=True, market_user_id=market_id,
                               expires_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1)))
    def ctx(uid, sid):
        return {
            "user_id": str(uid), "tenant_id": "",
            "_actor_authorization": bind_agent_actor_scope(session_id=sid, user_id=str(uid)),
        }
    context = ctx(1, "fixture-owner-session")
    other = ctx(2, "fixture-other-session")
    owner = live_input_owner(context)
    assert owner == InputOwner(1, 11, None)
    assert not live_input_allowed(context, TOOL_ID, "search_x")
    with factory.begin() as db:
        write_grant(db, owner, expected_revision=0, active=True, employee_id="")
    assert live_input_allowed(context, TOOL_ID, "search_x")
    assert not live_input_allowed(other, TOOL_ID, "search_x")
    assert not live_input_allowed({**context, "user_id": "2"}, TOOL_ID, "search_x")
    assert not live_input_allowed({**context, "_credential_authorization": {}}, TOOL_ID, "search_x")
    assert not live_input_allowed(context, TOOL_ID, "send_dm")
    with factory.begin() as db:
        row = db.query(UserSession).filter_by(session_id="fixture-owner-session").one()
        row.market_is_admin = False
    assert not live_input_allowed(context, TOOL_ID, "search_x")
    engine.dispose()
