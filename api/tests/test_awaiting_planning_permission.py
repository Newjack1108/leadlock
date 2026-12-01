"""Test awaiting planning permission flag and chasing exclusion."""
from datetime import datetime, date
from decimal import Decimal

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
    SuggestedAction,
    OrderAuditEvent,
)
from app.reminder_service import quote_excluded_from_stale_reminders


def test_awaiting_planning_permission_excludes_from_stale_check():
    """Quotes marked as awaiting planning permission should be excluded from stale reminders."""
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)

    with Session(engine) as session:
        user = User(
            email="planning@example.com",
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

        # Create regular quote
        regular_quote = Quote(
            quote_number="QT-REG-001",
            status=QuoteStatus.SENT,
            subtotal=Decimal("1000.00"),
            total_amount=Decimal("1000.00"),
            created_by_id=user.id,
            customer_id=customer.id,
            sent_at=datetime.utcnow(),
        )
        session.add(regular_quote)

        # Create quote awaiting planning
        planning_quote = Quote(
            quote_number="QT-PLAN-001",
            status=QuoteStatus.SENT,
            subtotal=Decimal("1000.00"),
            total_amount=Decimal("1000.00"),
            created_by_id=user.id,
            customer_id=customer.id,
            sent_at=datetime.utcnow(),
            awaiting_planning_permission=True,
        )
        session.add(planning_quote)
        session.commit()
        session.refresh(regular_quote)
        session.refresh(planning_quote)

        # Test exclusion function
        assert not quote_excluded_from_stale_reminders(regular_quote)
        assert quote_excluded_from_stale_reminders(planning_quote)


def test_toggle_awaiting_planning_permission():
    """Test toggling the awaiting planning permission flag."""
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)

    with Session(engine) as session:
        user = User(
            email="planning@example.com",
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

        quote = Quote(
            quote_number="QT-API-001",
            status=QuoteStatus.SENT,
            subtotal=Decimal("1000.00"),
            total_amount=Decimal("1000.00"),
            created_by_id=user.id,
            customer_id=customer.id,
            sent_at=datetime.utcnow(),
        )
        session.add(quote)
        session.commit()
        session.refresh(quote)

        # Set the flag
        quote.awaiting_planning_permission = True
        quote.awaiting_planning_permission_set_by_id = user.id
        quote.awaiting_planning_permission_set_at = datetime.utcnow()
        quote.awaiting_planning_permission_note = "Customer applied for planning"
        quote.awaiting_planning_permission_expected_decision_date = date(2026, 12, 31)
        session.add(quote)
        session.commit()
        session.refresh(quote)

        assert quote.awaiting_planning_permission is True
        assert quote.awaiting_planning_permission_note == "Customer applied for planning"
        assert quote.awaiting_planning_permission_expected_decision_date == date(2026, 12, 31)

        # Clear the flag
        quote.awaiting_planning_permission = False
        quote.awaiting_planning_permission_set_by_id = None
        quote.awaiting_planning_permission_set_at = None
        quote.awaiting_planning_permission_note = None
        quote.awaiting_planning_permission_expected_decision_date = None
        session.add(quote)
        session.commit()
        session.refresh(quote)

        assert quote.awaiting_planning_permission is False
        assert quote.awaiting_planning_permission_note is None


def test_awaiting_planning_filter_on_quotes_list():
    """Test filtering quotes by awaiting_planning flag using WHERE clause logic."""
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)

    with Session(engine) as session:
        user = User(
            email="planning@example.com",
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

        # Create regular quote
        regular = Quote(
            quote_number="QT-FILT-REG",
            status=QuoteStatus.SENT,
            subtotal=Decimal("100.00"),
            total_amount=Decimal("100.00"),
            created_by_id=user.id,
            customer_id=customer.id,
            sent_at=datetime.utcnow(),
        )
        session.add(regular)

        # Create quote awaiting planning
        planning = Quote(
            quote_number="QT-FILT-PLAN",
            status=QuoteStatus.SENT,
            subtotal=Decimal("100.00"),
            total_amount=Decimal("100.00"),
            created_by_id=user.id,
            customer_id=customer.id,
            sent_at=datetime.utcnow(),
            awaiting_planning_permission=True,
        )
        session.add(planning)
        session.commit()

        # Query all quotes
        all_quotes = session.exec(select(Quote)).all()
        assert len(all_quotes) == 2

        # Query only awaiting planning
        planning_quotes = session.exec(
            select(Quote).where(Quote.awaiting_planning_permission == True)
        ).all()
        assert len(planning_quotes) == 1
        assert planning_quotes[0].quote_number == "QT-FILT-PLAN"


def test_reminders_dismissed_when_flag_set():
    """Test that reminders can be dismissed when flag is set (simulates endpoint logic)."""
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)

    with Session(engine) as session:
        user = User(
            email="planning@example.com",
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

        quote = Quote(
            quote_number="QT-REM-001",
            status=QuoteStatus.SENT,
            subtotal=Decimal("1000.00"),
            total_amount=Decimal("1000.00"),
            created_by_id=user.id,
            customer_id=customer.id,
            sent_at=datetime.utcnow(),
        )
        session.add(quote)
        session.commit()
        session.refresh(quote)

        # Create a reminder for this quote
        reminder = Reminder(
            reminder_type=ReminderType.QUOTE_STALE,
            quote_id=quote.id,
            customer_id=customer.id,
            assigned_to_id=user.id,
            priority=ReminderPriority.MEDIUM,
            title="Test reminder",
            message="Test message",
            suggested_action=SuggestedAction.FOLLOW_UP,
            days_stale=5,
        )
        session.add(reminder)
        session.commit()
        session.refresh(reminder)

        # Verify reminder is open
        assert reminder.dismissed_at is None

        # Set the planning flag and dismiss reminders (simulates endpoint logic)
        quote.awaiting_planning_permission = True
        quote.awaiting_planning_permission_set_by_id = user.id
        quote.awaiting_planning_permission_set_at = datetime.utcnow()
        
        # Dismiss open reminders for this quote
        open_reminders = session.exec(
            select(Reminder).where(
                Reminder.quote_id == quote.id,
                Reminder.dismissed_at == None,
            )
        ).all()
        for r in open_reminders:
            r.dismissed_at = datetime.utcnow()
            session.add(r)
        
        session.add(quote)
        session.commit()
        session.refresh(reminder)

        # Verify reminder is dismissed
        assert reminder.dismissed_at is not None
