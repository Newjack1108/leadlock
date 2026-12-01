"""Test planning decision date reminder generation."""
import os

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from datetime import datetime, date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.models import (
    Quote,
    QuoteStatus,
    User,
    UserRole,
    Customer,
    Reminder,
    ReminderType,
    ReminderPriority,
)
from app.reminder_service import generate_planning_decision_reminders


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


def test_planning_decision_reminder_on_due_date(sqlite_engine):
    """Test that reminder is created when decision date arrives."""
    with Session(sqlite_engine) as session:
        user = User(
            email="test@example.com",
            hashed_password="x",
            full_name="Test User",
            role=UserRole.DIRECTOR,
        )
        session.add(user)
        session.commit()
        session.refresh(user)

        customer = Customer(
            customer_number="CUST-001",
            name="Test Customer",
        )
        session.add(customer)
        session.commit()
        session.refresh(customer)

        # Quote awaiting planning with decision date today
        quote = Quote(
            quote_number="QT-DUE-001",
            status=QuoteStatus.SENT,
            subtotal=Decimal("1000.00"),
            total_amount=Decimal("1000.00"),
            created_by_id=user.id,
            customer_id=customer.id,
            sent_at=datetime.utcnow(),
            awaiting_planning_permission=True,
            awaiting_planning_permission_expected_decision_date=date.today(),
        )
        session.add(quote)
        session.commit()
        session.refresh(quote)

        # Generate reminders
        count = generate_planning_decision_reminders(session, user.id)
        assert count == 1

        # Verify reminder was created
        reminder = session.exec(
            select(Reminder).where(Reminder.quote_id == quote.id)
        ).first()
        assert reminder is not None
        assert reminder.reminder_type == ReminderType.MANUAL
        assert "Planning decision" in reminder.title
        assert reminder.assigned_to_id == user.id


def test_planning_decision_reminder_past_due(sqlite_engine):
    """Test that reminder is created for overdue decision dates."""
    with Session(sqlite_engine) as session:
        user = User(
            email="test2@example.com",
            hashed_password="x",
            full_name="Test User",
            role=UserRole.DIRECTOR,
        )
        session.add(user)
        session.commit()
        session.refresh(user)

        customer = Customer(
            customer_number="CUST-002",
            name="Test Customer",
        )
        session.add(customer)
        session.commit()
        session.refresh(customer)

        # Quote with decision date 3 days ago
        past_date = date.today() - timedelta(days=3)
        quote = Quote(
            quote_number="QT-PAST-001",
            status=QuoteStatus.SENT,
            subtotal=Decimal("1000.00"),
            total_amount=Decimal("1000.00"),
            created_by_id=user.id,
            customer_id=customer.id,
            sent_at=datetime.utcnow(),
            awaiting_planning_permission=True,
            awaiting_planning_permission_expected_decision_date=past_date,
        )
        session.add(quote)
        session.commit()
        session.refresh(quote)

        # Generate reminders
        count = generate_planning_decision_reminders(session, user.id)
        assert count == 1

        # Verify reminder mentions being overdue
        reminder = session.exec(
            select(Reminder).where(Reminder.quote_id == quote.id)
        ).first()
        assert reminder is not None
        assert "3 days ago" in reminder.message or "3 day" in reminder.message


def test_planning_decision_no_reminder_for_future_date(sqlite_engine):
    """Test that no reminder is created for future decision dates."""
    with Session(sqlite_engine) as session:
        user = User(
            email="test3@example.com",
            hashed_password="x",
            full_name="Test User",
            role=UserRole.DIRECTOR,
        )
        session.add(user)
        session.commit()
        session.refresh(user)

        customer = Customer(
            customer_number="CUST-003",
            name="Test Customer",
        )
        session.add(customer)
        session.commit()
        session.refresh(customer)

        # Quote with future decision date
        future_date = date.today() + timedelta(days=7)
        quote = Quote(
            quote_number="QT-FUT-001",
            status=QuoteStatus.SENT,
            subtotal=Decimal("1000.00"),
            total_amount=Decimal("1000.00"),
            created_by_id=user.id,
            customer_id=customer.id,
            sent_at=datetime.utcnow(),
            awaiting_planning_permission=True,
            awaiting_planning_permission_expected_decision_date=future_date,
        )
        session.add(quote)
        session.commit()

        # Should not generate reminder
        count = generate_planning_decision_reminders(session, user.id)
        assert count == 0


def test_planning_decision_no_duplicate_reminders(sqlite_engine):
    """Test that duplicate reminders are not created."""
    with Session(sqlite_engine) as session:
        user = User(
            email="test4@example.com",
            hashed_password="x",
            full_name="Test User",
            role=UserRole.DIRECTOR,
        )
        session.add(user)
        session.commit()
        session.refresh(user)

        customer = Customer(
            customer_number="CUST-004",
            name="Test Customer",
        )
        session.add(customer)
        session.commit()
        session.refresh(customer)

        quote = Quote(
            quote_number="QT-NODUP-001",
            status=QuoteStatus.SENT,
            subtotal=Decimal("1000.00"),
            total_amount=Decimal("1000.00"),
            created_by_id=user.id,
            customer_id=customer.id,
            sent_at=datetime.utcnow(),
            awaiting_planning_permission=True,
            awaiting_planning_permission_expected_decision_date=date.today(),
        )
        session.add(quote)
        session.commit()
        session.refresh(quote)

        # Generate once
        count1 = generate_planning_decision_reminders(session, user.id)
        assert count1 == 1

        # Generate again - should not create duplicate
        count2 = generate_planning_decision_reminders(session, user.id)
        assert count2 == 0

        # Verify only one reminder exists
        reminders = session.exec(
            select(Reminder).where(Reminder.quote_id == quote.id)
        ).all()
        assert len(reminders) == 1
