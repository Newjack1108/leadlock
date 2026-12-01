"""PATCH /api/quotes/{id}/awaiting-planning-permission records audit metadata and returns the flag."""
import os

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from datetime import date, datetime
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.database import get_session
from app.models import (
    Customer,
    OrderAuditEvent,
    Quote,
    QuoteStatus,
    Reminder,
    ReminderPriority,
    ReminderType,
    SuggestedAction,
    User,
    UserRole,
)
from app.routers import quotes as quotes_router


@pytest.fixture()
def sqlite_engine():
    import app.models  # noqa: F401

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    return engine


@pytest.fixture()
def api_client(sqlite_engine):
    app = FastAPI()
    app.include_router(quotes_router.router)

    def _override_session():
        with Session(sqlite_engine) as session:
            yield session

    app.dependency_overrides[get_session] = _override_session

    with Session(sqlite_engine) as session:
        user = User(
            email="planning-api@example.com",
            hashed_password="x",
            full_name="Planning Tester",
            role=UserRole.DIRECTOR,
        )
        session.add(user)
        session.commit()

    async def _override_user():
        with Session(sqlite_engine) as session:
            user = session.exec(select(User).where(User.email == "planning-api@example.com")).first()
            assert user is not None
            return user

    from app.auth import get_current_user

    app.dependency_overrides[get_current_user] = _override_user

    with TestClient(app) as client:
        yield client, sqlite_engine
    app.dependency_overrides.clear()


def _user_id(engine) -> int:
    with Session(engine) as session:
        user = session.exec(select(User).where(User.email == "planning-api@example.com")).first()
        assert user is not None
        return user.id


def test_set_and_clear_awaiting_planning_permission(api_client):
    client, engine = api_client
    user_id = _user_id(engine)
    with Session(engine) as session:
        customer = Customer(customer_number="CUST-PLAN-API", name="Planning Customer")
        session.add(customer)
        session.commit()
        session.refresh(customer)

        quote = Quote(
            quote_number="QT-PLAN-API",
            status=QuoteStatus.SENT,
            subtotal=Decimal("1000.00"),
            total_amount=Decimal("1000.00"),
            created_by_id=user_id,
            customer_id=customer.id,
            sent_at=datetime.utcnow(),
        )
        session.add(quote)
        session.commit()
        session.refresh(quote)

        reminder = Reminder(
            reminder_type=ReminderType.QUOTE_STALE,
            quote_id=quote.id,
            customer_id=customer.id,
            assigned_to_id=user_id,
            priority=ReminderPriority.MEDIUM,
            title="Follow up quote",
            message="Quote has gone quiet",
            suggested_action=SuggestedAction.FOLLOW_UP,
            days_stale=5,
        )
        session.add(reminder)
        session.commit()
        quote_id = quote.id
        reminder_id = reminder.id

    set_response = client.patch(
        f"/api/quotes/{quote_id}/awaiting-planning-permission",
        json={
            "awaiting_planning_permission": True,
            "note": "Application submitted",
            "expected_decision_date": "2026-12-31",
        },
    )
    assert set_response.status_code == 200, set_response.text
    body = set_response.json()
    assert body["awaiting_planning_permission"] is True
    assert body["awaiting_planning_permission_note"] == "Application submitted"
    assert body["awaiting_planning_permission_expected_decision_date"] == "2026-12-31"
    assert body["awaiting_planning_permission_set_by_id"] == user_id
    assert body["awaiting_planning_permission_set_at"] is not None

    get_response = client.get(f"/api/quotes/{quote_id}")
    assert get_response.status_code == 200, get_response.text
    fetched = get_response.json()
    assert fetched["awaiting_planning_permission"] is True
    assert fetched["awaiting_planning_permission_note"] == "Application submitted"
    assert fetched["awaiting_planning_permission_expected_decision_date"] == "2026-12-31"

    list_response = client.get("/api/quotes", params={"awaitingPlanning": "true"})
    assert list_response.status_code == 200, list_response.text
    listed = [item for item in list_response.json()["items"] if item["id"] == quote_id]
    assert len(listed) == 1
    assert listed[0]["awaiting_planning_permission"] is True
    assert listed[0]["awaiting_planning_permission_note"] == "Application submitted"
    assert listed[0]["awaiting_planning_permission_expected_decision_date"] == "2026-12-31"

    with Session(engine) as session:
        reminder = session.get(Reminder, reminder_id)
        assert reminder is not None
        assert reminder.dismissed_at is not None

        events = session.exec(
            select(OrderAuditEvent).where(OrderAuditEvent.customer_id == body["customer_id"])
        ).all()
        assert len(events) == 1
        event = events[0]
        assert event.event_type == "quote_awaiting_planning_set"
        assert event.details["quote_number"] == "QT-PLAN-API"
        assert event.details["note"] == "Application submitted"
        assert event.details["expected_decision_date"] == "2026-12-31"
        assert event.details["quote_id"] == quote_id
        assert event.created_by_id == user_id

    clear_response = client.patch(
        f"/api/quotes/{quote_id}/awaiting-planning-permission",
        json={"awaiting_planning_permission": False},
    )
    assert clear_response.status_code == 200, clear_response.text
    cleared = clear_response.json()
    assert cleared["awaiting_planning_permission"] is False
    assert cleared["awaiting_planning_permission_note"] is None
    assert cleared["awaiting_planning_permission_expected_decision_date"] is None

    with Session(engine) as session:
        events = session.exec(
            select(OrderAuditEvent)
            .where(OrderAuditEvent.event_type == "quote_awaiting_planning_cleared")
        ).all()
        assert len(events) == 1
        assert events[0].details["quote_number"] == "QT-PLAN-API"
        assert events[0].details["quote_id"] == quote_id
