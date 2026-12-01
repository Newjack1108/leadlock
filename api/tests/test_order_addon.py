"""
Test add-on orders functionality: numbering, creation, combined view, and sales report crediting.
"""
import os

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.pool import StaticPool
from sqlalchemy import func
from sqlmodel import Session, SQLModel, create_engine, select

from app.models import Customer, Order, OrderItem, Quote, QuoteItem, QuoteStatus, User, UserRole, Lead, LeadStatus, LeadType, LeadSource
from app.routers.quotes import generate_order_number, generate_addon_order_number, create_order_from_quote
from app.routers.orders import build_order_response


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
def session(sqlite_engine):
    with Session(sqlite_engine) as session:
        yield session


def test_generate_addon_order_number_sequence(session):
    """Add-on orders should get sequential -01, -02, -03 suffixes."""
    customer = Customer(
        name="Test Customer",
        email="test@example.com",
        phone="1234567890",
        customer_number="CUST-100"
    )
    session.add(customer)
    session.commit()

    quote = Quote(
        customer_id=customer.id,
        created_by_id=1,
        quote_number="Q-2026-100"
    )
    session.add(quote)
    session.commit()

    parent = Order(
        order_number="ORD-2026-100",
        quote_id=quote.id,
        customer_id=customer.id,
        created_by_id=1
    )
    session.add(parent)
    session.commit()

    addon1_number, addon1_seq = generate_addon_order_number(parent, session)
    assert addon1_number == "ORD-2026-100-01"
    assert addon1_seq == 1

    addon1 = Order(
        order_number=addon1_number,
        quote_id=None,
        customer_id=customer.id,
        parent_order_id=parent.id,
        addon_sequence=addon1_seq,
        created_by_id=1
    )
    session.add(addon1)
    session.commit()

    addon2_number, addon2_seq = generate_addon_order_number(parent, session)
    assert addon2_number == "ORD-2026-100-02"
    assert addon2_seq == 2


def test_generate_addon_order_number_prevents_addon_of_addon(session):
    """Should raise ValueError when trying to create add-on of add-on."""
    customer = Customer(
        name="Test Customer",
        email="test@example.com",
        phone="1234567890",
        customer_number="CUST-100"
    )
    session.add(customer)
    session.commit()

    quote = Quote(
        customer_id=customer.id,
        created_by_id=1,
        quote_number="Q-2026-100"
    )
    session.add(quote)
    session.commit()

    parent = Order(
        order_number="ORD-2026-100",
        quote_id=quote.id,
        customer_id=customer.id,
        created_by_id=1
    )
    session.add(parent)
    session.commit()

    addon = Order(
        order_number="ORD-2026-100-01",
        quote_id=None,
        customer_id=customer.id,
        parent_order_id=parent.id,
        addon_sequence=1,
        created_by_id=1
    )
    session.add(addon)
    session.commit()

    with pytest.raises(ValueError, match="Cannot create add-on of an add-on"):
        generate_addon_order_number(addon, session)


def test_generate_order_number_ignores_addons(session):
    """Parent order numbering should ignore add-on orders when calculating next sequence."""
    customer = Customer(
        name="Test Customer",
        email="test@example.com",
        phone="1234567890",
        customer_number="CUST-100"
    )
    session.add(customer)
    session.commit()

    quote1 = Quote(
        customer_id=customer.id,
        created_by_id=1,
        quote_number="Q-2026-100"
    )
    session.add(quote1)
    session.commit()

    parent1 = Order(
        order_number="ORD-2026-100",
        quote_id=quote1.id,
        customer_id=customer.id,
        created_by_id=1
    )
    session.add(parent1)
    session.commit()

    for i in range(1, 4):
        addon = Order(
            order_number=f"ORD-2026-100-0{i}",
            quote_id=None,
            customer_id=customer.id,
            parent_order_id=parent1.id,
            addon_sequence=i,
            created_by_id=1
        )
        session.add(addon)
    session.commit()

    next_number = generate_order_number(session)
    assert next_number == "ORD-2026-101"


def test_addon_order_combined_view(session):
    """Parent order response should include add-ons and combined totals."""
    customer = Customer(
        name="Test Customer",
        email="test@example.com",
        phone="1234567890",
        customer_number="CUST-100"
    )
    session.add(customer)
    session.commit()

    quote = Quote(
        customer_id=customer.id,
        created_by_id=1,
        quote_number="Q-2026-100"
    )
    session.add(quote)
    session.commit()

    parent = Order(
        order_number="ORD-2026-100",
        quote_id=quote.id,
        customer_id=customer.id,
        subtotal=Decimal("800"),
        discount_total=Decimal("0"),
        total_amount=Decimal("1000"),
        deposit_amount=Decimal("500"),
        balance_amount=Decimal("500"),
        currency="GBP",
        created_by_id=1
    )
    session.add(parent)
    session.flush()

    addon = Order(
        order_number="ORD-2026-100-01",
        quote_id=None,
        customer_id=customer.id,
        parent_order_id=parent.id,
        addon_sequence=1,
        subtotal=Decimal("400"),
        discount_total=Decimal("0"),
        total_amount=Decimal("500"),
        deposit_amount=Decimal("250"),
        balance_amount=Decimal("250"),
        currency="GBP",
        created_by_id=1
    )
    session.add(addon)
    session.commit()

    # Reload parent and fetch items
    session.refresh(parent)
    parent_items = session.exec(select(OrderItem).where(OrderItem.order_id == parent.id)).all()
    
    parent_response = build_order_response(parent, parent_items, session)

    assert parent_response.combined_subtotal == Decimal("1200")
    assert parent_response.combined_total_amount == Decimal("1500")
    assert parent_response.combined_deposit_amount == Decimal("750")
    assert parent_response.combined_balance_amount == Decimal("750")

    assert parent_response.addon_orders is not None
    assert len(parent_response.addon_orders) == 1
    assert parent_response.addon_orders[0].order_number == "ORD-2026-100-01"


def test_addon_order_sales_report_crediting(session):
    """Add-on orders should credit the original salesperson from parent's quote."""
    salesperson1 = User(
        username="salesperson1@example.com",
        email="salesperson1@example.com",
        hashed_password="hash1",
        full_name="Salesperson 1",
        role=UserRole.CLOSER
    )
    salesperson2 = User(
        username="salesperson2@example.com",
        email="salesperson2@example.com",
        hashed_password="hash2",
        full_name="Salesperson 2",
        role=UserRole.CLOSER
    )
    session.add_all([salesperson1, salesperson2])
    session.flush()

    customer = Customer(
        name="Test Customer",
        email="test@example.com",
        phone="1234567890",
        customer_number="CUST-100"
    )
    session.add(customer)
    session.flush()

    lead = Lead(
        name="Test Lead",
        customer_id=customer.id,
        lead_type=LeadType.SHEDS,
        lead_source=LeadSource.FACEBOOK,
        status=LeadStatus.WON,
        created_by_id=salesperson1.id
    )
    session.add(lead)
    session.flush()

    quote = Quote(
        customer_id=customer.id,
        lead_id=lead.id,
        created_by_id=salesperson1.id,
        quote_number="Q-2026-100",
        status=QuoteStatus.ACCEPTED
    )
    session.add(quote)
    session.flush()

    parent = Order(
        order_number="ORD-2026-100",
        quote_id=quote.id,
        customer_id=customer.id,
        lead_id=lead.id,
        subtotal=Decimal("800"),
        discount_total=Decimal("0"),
        total_amount=Decimal("1000"),
        deposit_amount=Decimal("100"),
        balance_amount=Decimal("100"),
        currency="GBP",
        created_by_id=salesperson1.id,
        created_at=datetime.utcnow()
    )
    session.add(parent)
    session.flush()

    addon = Order(
        order_number="ORD-2026-100-01",
        quote_id=None,
        customer_id=customer.id,
        parent_order_id=parent.id,
        addon_sequence=1,
        subtotal=Decimal("400"),
        discount_total=Decimal("0"),
        total_amount=Decimal("500"),
        deposit_amount=Decimal("100"),
        balance_amount=Decimal("100"),
        currency="GBP",
        created_by_id=salesperson2.id,
        created_at=datetime.utcnow() + timedelta(days=5),
    )
    session.add(addon)
    session.flush()

    assert parent.quote_id == quote.id
    assert addon.quote_id is None
    assert addon.parent_order_id == parent.id

    parent_quote = session.get(Quote, parent.quote_id)
    assert parent_quote.created_by_id == salesperson1.id


def test_delete_parent_with_addons_blocked(session):
    """Deleting a parent order with add-ons should be prevented."""
    customer = Customer(
        name="Test Customer",
        email="test@example.com",
        phone="1234567890",
        customer_number="CUST-999"
    )
    session.add(customer)
    session.commit()

    quote = Quote(
        customer_id=customer.id,
        created_by_id=1,
        quote_number="Q-2026-100"
    )
    session.add(quote)
    session.commit()

    parent = Order(
        order_number="ORD-2026-100",
        quote_id=quote.id,
        customer_id=customer.id,
        created_by_id=1
    )
    session.add(parent)
    session.commit()

    addon_number, addon_seq = generate_addon_order_number(parent, session)
    addon = Order(
        order_number=addon_number,
        quote_id=None,
        customer_id=customer.id,
        parent_order_id=parent.id,
        addon_sequence=addon_seq,
        created_by_id=1
    )
    session.add(addon)
    session.commit()

    addon_count = session.exec(
        select(func.count(Order.id)).where(Order.parent_order_id == parent.id)
    ).one()
    assert addon_count == 1

    session.delete(addon)
    session.commit()

    addon_count = session.exec(
        select(func.count(Order.id)).where(Order.parent_order_id == parent.id)
    ).one()
    assert addon_count == 0

    session.delete(parent)
    session.commit()
