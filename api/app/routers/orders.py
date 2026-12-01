import asyncio
import os
import re
import secrets
import uuid
from html import escape
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlmodel import Session, select
from typing import List, Literal, Optional
from sqlalchemy import and_, case, func, or_, true
import httpx
from app.database import get_session
from app.models import (
    Order,
    OrderItem,
    OrderAuditEvent,
    Customer,
    CompanySettings,
    AccessSheetRequest,
    Product,
    Quote,
    Lead,
    LeadType,
    QuoteFulfillmentMethod,
    Activity,
    ActivityType,
    SmsMessage,
    SmsDirection,
    Email,
    EmailDirection,
    EmailTemplate,
    SmsTemplate,
)
from app.auth import get_current_user
from app.delivery_location import (
    assert_alternate_delivery_valid,
    build_delivery_address,
    delivery_location_response_fields,
    has_full_delivery_address,
    sync_delivery_location_from_payload,
)
from app.constants import LIST_PAGE_SIZE_DEFAULT, LIST_PAGE_SIZE_MAX
from app.delivery_install_amount import sum_delivery_install_ex_vat
from app.order_payment import is_deposit_paid, is_paid_in_full, reconcile_payment_flags_from_update
from app.order_route_metrics import resolve_order_route_metrics
from app.schemas import (
    OrderResponse,
    OrderListResponse,
    OrderItemResponse,
    OrderUpdate,
    OrderAddonCreate,
    AccessSheetSendResponse,
    AccessSheetResponse,
    CustomerHistoryEventType,
    OrderSendPaymentLinkRequest,
    OrderSendPaymentLinkResponse,
    OrderSendReviewRequestRequest,
    OrderSendReviewRequestResponse,
)
from app.review_request_service import (
    is_returning_customer_for_review,
    on_installation_completed,
    on_installation_uncompleted,
    send_review_request_to_customer,
    create_review_reminder,
)
from app.models import Reminder, ReminderType
from app.models import User
from app.invoice_pdf_service import generate_deposit_paid_invoice_pdf, generate_paid_in_full_invoice_pdf
from app.report_pdf_service import generate_orders_list_pdf
from app.make_xero_service import push_order_invoice_to_make
from app.order_delete import delete_order_cascade
from app.order_audit import record_order_audit_event
from app.payment_link_service import (
    assert_payment_message_links,
    validate_payment_url,
    resolve_payment_url,
    payment_link_template_context,
    default_payment_sms_body,
    default_payment_email_subject,
    default_payment_email_html,
)
from app.email_service import send_email, is_email_configured, build_activity_email_notes, _html_to_plain
from app.email_template_service import render_email_template
from app.sms_template_service import render_sms_template
from app.sms_service import (
    send_sms,
    resolve_sms_to_phone,
    normalize_phone,
    is_unsubscribed_recipient_error,
)

router = APIRouter(prefix="/api/orders", tags=["orders"])

_PAYMENT_FIELDS = ("deposit_paid", "balance_paid", "paid_in_full")
_INSTALLATION_FIELDS = ("installation_booked", "installation_completed")
_ORDER_FIELD_LABELS = {
    "deposit_paid": "Deposit paid",
    "balance_paid": "Balance paid",
    "paid_in_full": "Paid in full",
    "installation_booked": "Installation booked",
    "installation_completed": "Installation completed",
}


def _collect_order_flag_changes(order: Order, old_values: dict[str, bool], fields: tuple[str, ...]) -> list[dict]:
    changes: list[dict] = []
    for field in fields:
        old_value = bool(old_values.get(field, False))
        new_value = bool(getattr(order, field) or False)
        if old_value == new_value:
            continue
        changes.append(
            {
                "field": field,
                "label": _ORDER_FIELD_LABELS[field],
                "old": old_value,
                "new": new_value,
            }
        )
    return changes


def _describe_order_flag_changes(changes: list[dict]) -> str:
    parts = []
    for change in changes:
        parts.append(f"{change['label']} {'marked' if change['new'] else 'cleared'}")
    return "; ".join(parts)


def _find_flag_change(changes: list[dict], field: str) -> bool | None:
    for change in changes:
        if change.get("field") == field:
            return bool(change.get("new"))
    return None


def generate_invoice_number(session: Session) -> str:
    """Generate a unique invoice number like INV-2025-001."""
    year = date.today().year
    statement = select(Order).where(Order.invoice_number.like(f"INV-{year}-%"))
    orders = session.exec(statement).all()
    if not orders:
        return f"INV-{year}-001"
    numbers = []
    for order in orders:
        if not order.invoice_number:
            continue
        try:
            num = int(order.invoice_number.split("-")[-1])
            numbers.append(num)
        except (ValueError, IndexError):
            continue
    if not numbers:
        return f"INV-{year}-001"
    next_num = max(numbers) + 1
    return f"INV-{year}-{next_num:03d}"


def _build_review_hub_url(order: Order, session: Session) -> str | None:
    from app.review_hub_service import build_hub_url_for_order

    if not order.installation_completed or not order.id:
        return None
    url = build_hub_url_for_order(order, session)
    return url or None


def _build_prize_draw_entry_response(order: Order, session: Session):
    from app.models import CompanySettings
    from app.review_prize_draw_service import (
        build_prize_draw_entry_response,
        ensure_prize_draw_entry,
        get_entry_for_order,
        is_prize_draw_enabled,
    )
    from app.schemas import PrizeDrawEntryResponse

    settings = session.exec(select(CompanySettings).limit(1)).first()
    if order.installation_completed and is_prize_draw_enabled(settings):
        ensure_prize_draw_entry(order, session)
        session.flush()
    entry = get_entry_for_order(session, order.id)
    data = build_prize_draw_entry_response(entry)
    if not data:
        return None
    return PrizeDrawEntryResponse(**data)


def _frontend_base_url() -> str:
    frontend = (os.getenv("FRONTEND_URL") or os.getenv("PUBLIC_FRONTEND_URL") or "").strip()
    if not frontend or not (frontend.startswith("http://") or frontend.startswith("https://")):
        return "https://leadlock-frontend-production.up.railway.app"
    return frontend.rstrip("/")


def _batch_latest_access_sheets(
    session: Session, order_ids: list[int]
) -> dict[int, AccessSheetRequest]:
    if not order_ids:
        return {}
    rows = session.exec(
        select(AccessSheetRequest)
        .where(AccessSheetRequest.order_id.in_(order_ids))
        .order_by(AccessSheetRequest.order_id, AccessSheetRequest.created_at.desc())
    ).all()
    by_order: dict[int, AccessSheetRequest] = {}
    for row in rows:
        if row.order_id is not None and row.order_id not in by_order:
            by_order[row.order_id] = row
    return by_order


def _batch_order_list_lookups(
    session: Session, orders: list[Order]
) -> tuple[dict[int, Customer], dict[int, Quote], dict[int, Lead], dict[int, AccessSheetRequest], dict[int, Order]]:
    order_ids = [o.id for o in orders if o.id is not None]
    customer_ids = list({o.customer_id for o in orders if o.customer_id})
    quote_ids = list({o.quote_id for o in orders if o.quote_id})
    parent_order_ids = list({o.parent_order_id for o in orders if o.parent_order_id})

    customers_by_id: dict[int, Customer] = {}
    if customer_ids:
        for customer in session.exec(select(Customer).where(Customer.id.in_(customer_ids))).all():
            if customer.id is not None:
                customers_by_id[customer.id] = customer

    quotes_by_id: dict[int, Quote] = {}
    lead_ids: set[int] = set()
    if quote_ids:
        for quote in session.exec(select(Quote).where(Quote.id.in_(quote_ids))).all():
            if quote.id is not None:
                quotes_by_id[quote.id] = quote
            if quote.lead_id:
                lead_ids.add(quote.lead_id)

    leads_by_id: dict[int, Lead] = {}
    if lead_ids:
        for lead in session.exec(select(Lead).where(Lead.id.in_(lead_ids))).all():
            if lead.id is not None:
                leads_by_id[lead.id] = lead

    parent_orders_by_id: dict[int, Order] = {}
    if parent_order_ids:
        for parent in session.exec(select(Order).where(Order.id.in_(parent_order_ids))).all():
            if parent.id is not None:
                parent_orders_by_id[parent.id] = parent

    access_by_order = _batch_latest_access_sheets(session, order_ids)
    return customers_by_id, quotes_by_id, leads_by_id, access_by_order, parent_orders_by_id


def build_order_list_response(
    order: Order,
    *,
    customer: Optional[Customer],
    lead: Optional[Lead],
    access_req: Optional[AccessSheetRequest],
    parent_order: Optional[Order],
    frontend_base: str,
) -> OrderResponse:
    """Lightweight order row for GET /api/orders (no line items or per-row DB queries)."""
    customer_name = customer.name if customer else None
    lead_type = lead.lead_type if lead else None
    lead_source = lead.lead_source if lead else None
    customer_since = customer.customer_since if customer else None
    is_ninox_origin = customer is not None and customer.source_system == "Ninox"
    parent_order_number = parent_order.order_number if parent_order else None
    access_sheet = None
    if access_req:
        access_sheet = AccessSheetResponse(
            access_sheet_url=f"{frontend_base}/access-sheet/{access_req.access_token}",
            completed=access_req.completed_at is not None,
            completed_at=access_req.completed_at,
            answers=None,
        )
    return OrderResponse(
        id=order.id,
        quote_id=order.quote_id,
        customer_id=order.customer_id,
        customer_name=customer_name,
        lead_type=lead_type,
        lead_source=lead_source,
        customer_since=customer_since,
        order_number=order.order_number,
        parent_order_id=order.parent_order_id,
        addon_sequence=order.addon_sequence,
        parent_order_number=parent_order_number,
        subtotal=order.subtotal,
        discount_total=order.discount_total,
        total_amount=order.total_amount,
        deposit_amount=order.deposit_amount,
        balance_amount=order.balance_amount,
        currency=order.currency,
        terms_and_conditions=order.terms_and_conditions,
        specification_sheet=order.specification_sheet,
        notes=order.notes,
        created_by_id=order.created_by_id,
        created_at=order.created_at,
        deposit_paid=order.deposit_paid,
        balance_paid=order.balance_paid,
        paid_in_full=order.paid_in_full,
        installation_booked=order.installation_booked,
        installation_completed=order.installation_completed,
        installation_completed_at=order.installation_completed_at,
        installation_scheduled_at=getattr(order, "installation_scheduled_at", None),
        installation_scheduled_end_at=getattr(order, "installation_scheduled_end_at", None),
        review_request_customer_sent_at=order.review_request_customer_sent_at,
        review_request_customer_channel=order.review_request_customer_channel,
        invoice_number=order.invoice_number,
        xero_invoice_id=order.xero_invoice_id,
        travel_time_hours_one_way=order.travel_time_hours_one_way,
        distance_miles_one_way=getattr(order, "distance_miles_one_way", None),
        fulfillment_method=getattr(order, "fulfillment_method", QuoteFulfillmentMethod.DELIVERY),
        **delivery_location_response_fields(order),
        payment_link_url=order.payment_link_url,
        is_ninox_origin=is_ninox_origin,
        delivery_install_ex_vat=None,
        delivery_install_label=None,
        items=[],
        access_sheet=access_sheet,
        review_hub_url=None,
        is_returning_customer_for_review=False,
        prize_draw_entry=None,
        sent_to_production_at=None,
        sent_to_production_by_id=None,
        sent_to_production_by_name=None,
    )


def _build_access_sheet_response(order_id: int, session: Session) -> AccessSheetResponse | None:
    """Build AccessSheetResponse from latest AccessSheetRequest for order."""
    req = session.exec(
        select(AccessSheetRequest)
        .where(AccessSheetRequest.order_id == order_id)
        .order_by(AccessSheetRequest.created_at.desc())
        .limit(1)
    ).first()
    if not req:
        return None

    access_sheet_url = f"{_frontend_base_url()}/access-sheet/{req.access_token}"

    return AccessSheetResponse(
        access_sheet_url=access_sheet_url,
        completed=req.completed_at is not None,
        completed_at=req.completed_at,
        answers=req.answers,
    )


def _get_latest_production_send(order_id: int, session: Session) -> tuple[datetime | None, int | None, str | None]:
    """Latest ORDER_SENT_TO_PRODUCTION audit event for this order."""
    row = session.exec(
        select(OrderAuditEvent, User)
        .outerjoin(User, OrderAuditEvent.created_by_id == User.id)
        .where(
            OrderAuditEvent.order_id == order_id,
            OrderAuditEvent.event_type == CustomerHistoryEventType.ORDER_SENT_TO_PRODUCTION.value,
        )
        .order_by(OrderAuditEvent.created_at.desc())
        .limit(1)
    ).first()
    if not row:
        return None, None, None
    audit_event, user = row
    return audit_event.created_at, audit_event.created_by_id, (user.full_name if user else None)


def build_order_response(order: Order, order_items: List[OrderItem], session: Session) -> OrderResponse:
    """Build OrderResponse with items, optional customer_name, and add-on orders for parent orders."""
    customer_name = None
    customer_source_system = None
    customer_since = None
    lead_type = None
    lead_source = None
    parent_order_number = None
    
    if order.customer_id:
        customer = session.exec(select(Customer).where(Customer.id == order.customer_id)).first()
        if customer:
            customer_name = customer.name
            customer_source_system = customer.source_system
            customer_since = customer.customer_since

    # For add-ons, fall back to parent's quote/lead data
    quote = None
    if order.quote_id:
        quote = session.exec(select(Quote).where(Quote.id == order.quote_id)).first()
    elif order.parent_order_id:
        # Add-on: get parent's quote
        parent = session.get(Order, order.parent_order_id)
        if parent and parent.quote_id:
            quote = session.exec(select(Quote).where(Quote.id == parent.quote_id)).first()
            parent_order_number = parent.order_number
    
    if quote and quote.lead_id:
        lead = session.exec(select(Lead).where(Lead.id == quote.lead_id)).first()
        if lead:
            lead_type = lead.lead_type
            lead_source = lead.lead_source
    
    is_ninox_origin = customer_source_system == "Ninox"

    access_sheet = _build_access_sheet_response(order.id, session)
    review_hub_url = _build_review_hub_url(order, session)
    is_returning_for_review = is_returning_customer_for_review(order, session)
    prize_draw_entry = _build_prize_draw_entry_response(order, session)
    sent_at, sent_by_id, sent_by_name = _get_latest_production_send(order.id, session)
    delivery_install_ex_vat, delivery_install_label = sum_delivery_install_ex_vat(order_items)

    # For parent orders, include add-ons and combined totals
    addon_orders_list = None
    combined_subtotal = None
    combined_discount_total = None
    combined_total_amount = None
    combined_deposit_amount = None
    combined_balance_amount = None
    
    if order.parent_order_id is None:  # This is a parent order
        # Fetch add-ons
        addons = list(session.exec(
            select(Order)
            .where(Order.parent_order_id == order.id)
            .order_by(Order.addon_sequence)
        ).all())
        
        if addons:
            # Build addon responses
            addon_orders_list = []
            for addon in addons:
                addon_items = list(session.exec(
                    select(OrderItem)
                    .where(OrderItem.order_id == addon.id)
                    .order_by(OrderItem.sort_order)
                ).all())
                addon_response = build_order_response(addon, addon_items, session)
                addon_orders_list.append(addon_response)
            
            # Calculate combined totals
            all_orders = [order] + addons
            combined_subtotal = sum(o.subtotal for o in all_orders)
            combined_discount_total = sum(o.discount_total for o in all_orders)
            combined_total_amount = sum(o.total_amount for o in all_orders)
            combined_deposit_amount = sum(o.deposit_amount for o in all_orders)
            combined_balance_amount = sum(o.balance_amount for o in all_orders)

    return OrderResponse(
        id=order.id,
        quote_id=order.quote_id,
        customer_id=order.customer_id,
        customer_name=customer_name,
        lead_type=lead_type,
        lead_source=lead_source,
        customer_since=customer_since,
        order_number=order.order_number,
        parent_order_id=order.parent_order_id,
        addon_sequence=order.addon_sequence,
        parent_order_number=parent_order_number,
        subtotal=order.subtotal,
        discount_total=order.discount_total,
        total_amount=order.total_amount,
        deposit_amount=order.deposit_amount,
        balance_amount=order.balance_amount,
        currency=order.currency,
        terms_and_conditions=order.terms_and_conditions,
        specification_sheet=order.specification_sheet,
        notes=order.notes,
        created_by_id=order.created_by_id,
        created_at=order.created_at,
        deposit_paid=order.deposit_paid,
        balance_paid=order.balance_paid,
        paid_in_full=order.paid_in_full,
        installation_booked=order.installation_booked,
        installation_completed=order.installation_completed,
        installation_completed_at=order.installation_completed_at,
        installation_scheduled_at=getattr(order, "installation_scheduled_at", None),
        installation_scheduled_end_at=getattr(order, "installation_scheduled_end_at", None),
        review_request_customer_sent_at=order.review_request_customer_sent_at,
        review_request_customer_channel=order.review_request_customer_channel,
        invoice_number=order.invoice_number,
        xero_invoice_id=order.xero_invoice_id,
        payment_link_url=order.payment_link_url,
        travel_time_hours_one_way=order.travel_time_hours_one_way,
        distance_miles_one_way=getattr(order, "distance_miles_one_way", None),
        fulfillment_method=getattr(order, "fulfillment_method", QuoteFulfillmentMethod.DELIVERY),
        **delivery_location_response_fields(order),
        is_ninox_origin=is_ninox_origin,
        delivery_install_ex_vat=delivery_install_ex_vat,
        delivery_install_label=delivery_install_label,
        items=[
            OrderItemResponse(
                id=item.id,
                order_id=item.order_id,
                quote_item_id=item.quote_item_id,
                product_id=item.product_id,
                description=item.description,
                quantity=item.quantity,
                unit_price=item.unit_price,
                line_total=item.line_total,
                discount_amount=item.discount_amount,
                final_line_total=item.final_line_total,
                sort_order=item.sort_order,
                is_custom=item.is_custom,
                line_type=getattr(item, "line_type", None),
            )
            for item in order_items
        ],
        access_sheet=access_sheet,
        review_hub_url=review_hub_url,
        is_returning_customer_for_review=is_returning_for_review,
        prize_draw_entry=prize_draw_entry,
        sent_to_production_at=sent_at,
        sent_to_production_by_id=sent_by_id,
        sent_to_production_by_name=sent_by_name,
        addon_orders=addon_orders_list,
        combined_subtotal=combined_subtotal,
        combined_discount_total=combined_discount_total,
        combined_total_amount=combined_total_amount,
        combined_deposit_amount=combined_deposit_amount,
        combined_balance_amount=combined_balance_amount,
    )


OrderListStatusFilter = Literal[
    "new", "deposit_paid", "installation_booked", "installation_completed", "completed", "all"
]
OrderListSortBy = Literal[
    "order_number",
    "customer",
    "customer_since",
    "lead_type",
    "lead_source",
    "total",
    "install_booked",
    "created",
]
OrderListSortDir = Literal["asc", "desc"]

ORDER_LIST_SORT_COLUMNS = {
    "order_number": Order.order_number,
    "customer": Customer.name,
    "customer_since": Customer.customer_since,
    "lead_type": Lead.lead_type,
    "lead_source": Lead.lead_source,
    "total": Order.total_amount,
    "install_booked": Order.installation_scheduled_at,
    "created": Order.created_at,
}
ORDER_LIST_EXPORT_MAX_ROWS = 2000


def _order_list_joins():
    return (
        select(Order)
        .outerjoin(Customer, Order.customer_id == Customer.id)
        .outerjoin(Quote, Order.quote_id == Quote.id)
        .outerjoin(Lead, Quote.lead_id == Lead.id)
    )


def _order_status_condition(status: OrderListStatusFilter):
    if status == "new":
        return and_(
            Order.deposit_paid == False,  # noqa: E712
            Order.balance_paid == False,  # noqa: E712
            Order.paid_in_full == False,  # noqa: E712
            Order.installation_booked == False,  # noqa: E712
            Order.installation_completed == False,  # noqa: E712
        )
    if status == "deposit_paid":
        return or_(
            Order.deposit_paid == True,  # noqa: E712
            Order.balance_paid == True,  # noqa: E712
            Order.paid_in_full == True,  # noqa: E712
        )
    if status == "installation_booked":
        return Order.installation_booked == True  # noqa: E712
    if status == "installation_completed":
        return Order.installation_completed == True  # noqa: E712
    if status == "completed":
        return or_(Order.paid_in_full == True, Order.balance_paid == True)  # noqa: E712
    return None


def _parse_created_date_bound(value: Optional[str], *, param_name: str) -> Optional[date]:
    if value is None or not str(value).strip():
        return None
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"{param_name} must use YYYY-MM-DD format",
        ) from exc


def _order_list_where_clause(
    *,
    search: Optional[str] = None,
    status: Optional[OrderListStatusFilter] = None,
    lead_type: Optional[str] = None,
    created_from: Optional[str] = None,
    created_to: Optional[str] = None,
):
    conditions = []

    if status and status != "all":
        status_condition = _order_status_condition(status)
        if status_condition is not None:
            conditions.append(status_condition)

    if lead_type:
        if lead_type == "unknown":
            conditions.append(
                or_(
                    Lead.id.is_(None),
                    Lead.lead_type.is_(None),
                    Lead.lead_type == LeadType.UNKNOWN,
                )
            )
        else:
            try:
                conditions.append(Lead.lead_type == LeadType(lead_type))
            except ValueError:
                raise HTTPException(status_code=422, detail=f"Invalid lead_type: {lead_type}")

    if search and search.strip():
        search_term = search.strip()
        term = f"%{search_term}%"
        
        # If searching for what looks like an order number (e.g., "ORD-2026-0123"),
        # also find add-ons by looking for "ORD-2026-0123-%"
        search_conditions = [
            Order.order_number.ilike(term),
            Customer.name.ilike(term),
        ]
        
        # If it looks like a base order number, also search for add-ons with that prefix
        if search_term.upper().startswith("ORD-"):
            # Remove any trailing wildcard characters for the prefix search
            clean_search = search_term.rstrip('%').rstrip('*')
            addon_pattern = f"{clean_search}-%"
            search_conditions.append(Order.order_number.ilike(addon_pattern))
        
        conditions.append(or_(*search_conditions))

    from_day = _parse_created_date_bound(created_from, param_name="created_from")
    to_day = _parse_created_date_bound(created_to, param_name="created_to")
    if from_day is not None and to_day is not None and to_day < from_day:
        raise HTTPException(status_code=400, detail="created_to must be on or after created_from")
    if from_day is not None:
        conditions.append(Order.created_at >= datetime.combine(from_day, time.min))
    if to_day is not None:
        conditions.append(Order.created_at < datetime.combine(to_day + timedelta(days=1), time.min))

    return and_(*conditions) if conditions else true()


def _order_list_order_by(sort_by: OrderListSortBy, sort_dir: OrderListSortDir):
    column = ORDER_LIST_SORT_COLUMNS[sort_by]
    nulls_last_key = case((column.is_(None), 1), else_=0)
    primary = column.asc() if sort_dir == "asc" else column.desc()
    tie = Order.id.asc() if sort_dir == "asc" else Order.id.desc()
    return [nulls_last_key, primary, tie]


def _count_matching_orders(session: Session, where_clause) -> int:
    count_stmt = (
        select(func.count(Order.id))
        .select_from(Order)
        .outerjoin(Customer, Order.customer_id == Customer.id)
        .outerjoin(Quote, Order.quote_id == Quote.id)
        .outerjoin(Lead, Quote.lead_id == Lead.id)
        .where(where_clause)
    )
    _total_row = session.exec(count_stmt).one()
    return int(_total_row[0]) if isinstance(_total_row, (tuple, list)) else int(_total_row)


def _fetch_matching_orders(
    session: Session,
    where_clause,
    *,
    sort_by: OrderListSortBy,
    sort_dir: OrderListSortDir,
    offset: Optional[int] = None,
    limit: Optional[int] = None,
) -> list[Order]:
    statement = (
        _order_list_joins()
        .where(where_clause)
        .order_by(*_order_list_order_by(sort_by, sort_dir))
    )
    if offset:
        statement = statement.offset(offset)
    if limit is not None:
        statement = statement.limit(limit)
    return list(session.exec(statement).all())


def _enum_display(value) -> Optional[str]:
    if value is None:
        return None
    raw = value.value if hasattr(value, "value") else str(value)
    if raw in ("UNKNOWN", "unknown"):
        return None
    return raw.replace("_", " ")


def _order_list_status_label(order: Order) -> str:
    parts: list[str] = []
    if is_deposit_paid(
        deposit_paid=bool(order.deposit_paid),
        balance_paid=bool(order.balance_paid),
        paid_in_full=bool(order.paid_in_full),
    ):
        parts.append("Deposit paid")
    if is_paid_in_full(balance_paid=bool(order.balance_paid), paid_in_full=bool(order.paid_in_full)):
        parts.append("Paid in full")
    if order.installation_booked:
        parts.append("Inst. booked")
    if order.installation_completed:
        parts.append("Inst. done")
    return ", ".join(parts) if parts else "—"


def _orders_pdf_filename(*, created_from: Optional[str], created_to: Optional[str]) -> str:
    from_part = (created_from or "").strip()
    to_part = (created_to or "").strip()
    if from_part and to_part:
        return f"orders-{from_part}-to-{to_part}.pdf"
    return f"orders-{date.today().isoformat()}.pdf"


@router.get("", response_model=OrderListResponse)
async def list_orders(
    search: Optional[str] = Query(None),
    status: Optional[OrderListStatusFilter] = Query(None),
    lead_type: Optional[str] = Query(None, alias="lead_type"),
    created_from: Optional[str] = Query(None, description="Filter by created_at start date (YYYY-MM-DD)."),
    created_to: Optional[str] = Query(None, description="Filter by created_at end date (YYYY-MM-DD)."),
    sort_by: OrderListSortBy = Query("created"),
    sort_dir: OrderListSortDir = Query("desc"),
    page: int = Query(1, ge=1),
    page_size: int = Query(LIST_PAGE_SIZE_DEFAULT, ge=1, le=LIST_PAGE_SIZE_MAX),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Paginated orders (newest first by default)."""
    where_clause = _order_list_where_clause(
        search=search,
        status=status,
        lead_type=lead_type,
        created_from=created_from,
        created_to=created_to,
    )
    total = _count_matching_orders(session, where_clause)
    orders = _fetch_matching_orders(
        session,
        where_clause,
        sort_by=sort_by,
        sort_dir=sort_dir,
        offset=(page - 1) * page_size,
        limit=page_size,
    )
    customers_by_id, quotes_by_id, leads_by_id, access_by_order, parent_orders_by_id = _batch_order_list_lookups(
        session, orders
    )
    frontend_base = _frontend_base_url()

    result = []
    for order in orders:
        customer = customers_by_id.get(order.customer_id) if order.customer_id else None
        quote = quotes_by_id.get(order.quote_id) if order.quote_id else None
        lead = leads_by_id.get(quote.lead_id) if quote and quote.lead_id else None
        access_req = access_by_order.get(order.id) if order.id else None
        parent_order = parent_orders_by_id.get(order.parent_order_id) if order.parent_order_id else None
        result.append(
            build_order_list_response(
                order,
                customer=customer,
                lead=lead,
                access_req=access_req,
                parent_order=parent_order,
                frontend_base=frontend_base,
            )
        )

    return OrderListResponse(items=result, total=total, page=page, page_size=page_size)


@router.get("/export.pdf")
async def export_orders_pdf(
    search: Optional[str] = Query(None),
    status: Optional[OrderListStatusFilter] = Query(None),
    lead_type: Optional[str] = Query(None, alias="lead_type"),
    created_from: Optional[str] = Query(None, description="Filter by created_at start date (YYYY-MM-DD)."),
    created_to: Optional[str] = Query(None, description="Filter by created_at end date (YYYY-MM-DD)."),
    sort_by: OrderListSortBy = Query("created"),
    sort_dir: OrderListSortDir = Query("desc"),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Download matching orders as a PDF (same filters/sort as the list, no pagination)."""
    where_clause = _order_list_where_clause(
        search=search,
        status=status,
        lead_type=lead_type,
        created_from=created_from,
        created_to=created_to,
    )
    total = _count_matching_orders(session, where_clause)
    orders = _fetch_matching_orders(
        session,
        where_clause,
        sort_by=sort_by,
        sort_dir=sort_dir,
        limit=ORDER_LIST_EXPORT_MAX_ROWS,
    )
    customers_by_id, quotes_by_id, leads_by_id, _access_by_order, _parent_orders_by_id = _batch_order_list_lookups(
        session, orders
    )

    rows = []
    for order in orders:
        customer = customers_by_id.get(order.customer_id) if order.customer_id else None
        quote = quotes_by_id.get(order.quote_id) if order.quote_id else None
        lead = leads_by_id.get(quote.lead_id) if quote and quote.lead_id else None
        rows.append(
            {
                "order_number": order.order_number,
                "customer_name": customer.name if customer else None,
                "lead_type": _enum_display(lead.lead_type if lead else None),
                "lead_source": _enum_display(lead.lead_source if lead else None),
                "customer_since": customer.customer_since if customer else None,
                "total_amount": float(order.total_amount or 0),
                "currency": order.currency or "GBP",
                "status": _order_list_status_label(order),
                "created_at": order.created_at,
            }
        )

    company_settings = session.exec(select(CompanySettings).limit(1)).first()
    company_name = (
        (company_settings.trading_name or company_settings.company_name or "LeadLock")
        if company_settings
        else "LeadLock"
    )
    try:
        buffer = generate_orders_list_pdf(
            {
                "rows": rows,
                "total": total,
                "included": len(rows),
                "created_from": (created_from or "").strip() or None,
                "created_to": (created_to or "").strip() or None,
                "status": status,
                "lead_type": lead_type,
                "search": (search or "").strip() or None,
                "sort_by": sort_by,
                "sort_dir": sort_dir,
            },
            company_name,
            company_settings=company_settings,
        )
        pdf_content = buffer.read()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error generating PDF: {str(e)}") from e

    filename = _orders_pdf_filename(created_from=created_from, created_to=created_to)
    return Response(
        content=pdf_content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/{order_id}", response_model=OrderResponse)
async def get_order(
    order_id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Get a single order by id."""
    order = session.exec(select(Order).where(Order.id == order_id)).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    items = session.exec(
        select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.sort_order)
    ).all()
    return build_order_response(order, list(items), session)


@router.post("/{parent_id}/add-on", response_model=OrderResponse)
async def create_addon_order(
    parent_id: int,
    addon_data: OrderAddonCreate,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Create an add-on order directly (no quote) for extra items added after original order."""
    from app.routers.quotes import generate_addon_order_number
    
    # Get parent order
    parent = session.exec(select(Order).where(Order.id == parent_id)).first()
    if not parent:
        raise HTTPException(status_code=404, detail="Parent order not found")
    
    # Prevent add-on of add-on
    if parent.parent_order_id is not None:
        root_parent = session.get(Order, parent.parent_order_id)
        if root_parent:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot create add-on of an add-on. Add to the root parent order {root_parent.order_number} instead."
            )
        raise HTTPException(status_code=400, detail="Cannot create add-on of an add-on")
    
    # Generate order number and sequence
    try:
        order_number, addon_seq = generate_addon_order_number(parent, session)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    
    # Calculate totals from items
    subtotal = Decimal("0")
    discount_total = Decimal("0")
    for item_data in addon_data.items:
        line_total = item_data.quantity * item_data.unit_price
        subtotal += line_total
        discount_total += item_data.discount_amount
    
    total_amount = subtotal - discount_total
    
    # Create add-on order (inherits from parent where appropriate)
    addon_order = Order(
        quote_id=None,  # Add-ons have no quote
        customer_id=parent.customer_id,
        order_number=order_number,
        parent_order_id=parent.id,
        addon_sequence=addon_seq,
        subtotal=subtotal,
        discount_total=discount_total,
        total_amount=total_amount,
        deposit_amount=Decimal("0"),  # Staff sets separately
        balance_amount=total_amount,  # Initially the full amount
        currency=parent.currency,
        notes=addon_data.notes,
        created_by_id=current_user.id,
        fulfillment_method=parent.fulfillment_method,
        use_alternate_delivery_address=parent.use_alternate_delivery_address,
        delivery_address_line1=parent.delivery_address_line1,
        delivery_address_line2=parent.delivery_address_line2,
        delivery_city=parent.delivery_city,
        delivery_county=parent.delivery_county,
        delivery_postcode=parent.delivery_postcode,
        delivery_country=parent.delivery_country,
        delivery_location_notes=parent.delivery_location_notes,
        delivery_what3words=parent.delivery_what3words,
    )
    
    session.add(addon_order)
    session.flush()
    
    # Create order items
    for idx, item_data in enumerate(addon_data.items):
        line_total = item_data.quantity * item_data.unit_price
        final_line_total = line_total - item_data.discount_amount
        
        order_item = OrderItem(
            order_id=addon_order.id,
            quote_item_id=None,
            product_id=item_data.product_id,
            description=item_data.description,
            quantity=item_data.quantity,
            unit_price=item_data.unit_price,
            line_total=line_total,
            discount_amount=item_data.discount_amount,
            final_line_total=final_line_total,
            sort_order=idx,
            is_custom=item_data.is_custom,
        )
        session.add(order_item)
    
    # Record audit event
    record_order_audit_event(
        session,
        event_type=CustomerHistoryEventType.ORDER_CREATED.value,
        title="Add-on Order Created",
        description=f"Add-on order {order_number} created for parent order {parent.order_number}",
        order=addon_order,
        metadata={
            "parent_order_number": parent.order_number,
            "addon_sequence": addon_seq,
            "is_addon": True,
        },
        created_by_id=current_user.id,
    )
    
    session.commit()
    session.refresh(addon_order)
    
    items = session.exec(
        select(OrderItem).where(OrderItem.order_id == addon_order.id).order_by(OrderItem.sort_order)
    ).all()
    
    return build_order_response(addon_order, list(items), session)


@router.delete("/{order_id}", status_code=204)
async def delete_order(
    order_id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Permanently delete this order (line items and access sheet data). The quote is not deleted.
    
    Parent orders with add-ons cannot be deleted - delete add-ons first.
    """
    order = session.exec(select(Order).where(Order.id == order_id)).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    
    # Prevent deleting parent with add-ons
    if order.parent_order_id is None:
        addon_count = session.exec(
            select(func.count(Order.id)).where(Order.parent_order_id == order.id)
        ).one()
        if addon_count > 0:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot delete parent order with {addon_count} add-on(s). Delete or cancel the add-ons first."
            )
    
    record_order_audit_event(
        session,
        event_type=CustomerHistoryEventType.ORDER_REMOVED.value,
        title="Order Removed",
        description=f"Order {order.order_number} was removed",
        order=order,
        metadata={"reason": "removed", "is_addon": order.parent_order_id is not None},
        created_by_id=current_user.id,
    )
    delete_order_cascade(session, order_id)
    session.commit()
    return Response(status_code=204)


@router.patch("/{order_id}", response_model=OrderResponse)
async def update_order(
    order_id: int,
    order_data: OrderUpdate,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Update order status fields (deposit_paid, balance_paid, etc.)."""
    order = session.exec(select(Order).where(Order.id == order_id)).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    old_flag_values = {
        field: bool(getattr(order, field) or False)
        for field in (*_PAYMENT_FIELDS, *_INSTALLATION_FIELDS)
    }
    update_dict = order_data.dict(exclude_unset=True)
    delivery_field_names = {
        "use_alternate_delivery_address",
        "delivery_address_line1",
        "delivery_address_line2",
        "delivery_city",
        "delivery_county",
        "delivery_postcode",
        "delivery_country",
        "delivery_location_notes",
        "delivery_what3words",
    }
    has_delivery_update = bool(delivery_field_names.intersection(update_dict))
    reconcile_payment_flags_from_update(update_dict, order)
    for field, value in update_dict.items():
        if field not in delivery_field_names:
            setattr(order, field, value)
    if has_delivery_update:
        sync_delivery_location_from_payload(order, order_data, partial=True)
        assert_alternate_delivery_valid(
            order.use_alternate_delivery_address,
            getattr(order, "fulfillment_method", QuoteFulfillmentMethod.DELIVERY),
            order.delivery_address_line1,
            order.delivery_city,
            order.delivery_postcode,
        )
    # Assign invoice_number when first payment is recorded
    if order.invoice_number is None and (order.deposit_paid or order.paid_in_full):
        order.invoice_number = generate_invoice_number(session)
    payment_changes = _collect_order_flag_changes(order, old_flag_values, _PAYMENT_FIELDS)
    installation_changes = _collect_order_flag_changes(order, old_flag_values, _INSTALLATION_FIELDS)
    if payment_changes:
        record_order_audit_event(
            session,
            event_type=CustomerHistoryEventType.ORDER_PAYMENT_UPDATED.value,
            title="Order Payment Updated",
            description=f"{_describe_order_flag_changes(payment_changes)} for order {order.order_number}",
            order=order,
            metadata={
                "changes": payment_changes,
                "invoice_number": order.invoice_number,
            },
            created_by_id=current_user.id,
        )
    if installation_changes:
        record_order_audit_event(
            session,
            event_type=CustomerHistoryEventType.ORDER_INSTALLATION_UPDATED.value,
            title="Order Installation Updated",
            description=f"{_describe_order_flag_changes(installation_changes)} for order {order.order_number}",
            order=order,
            metadata={"changes": installation_changes},
            created_by_id=current_user.id,
        )
        completed_change = _find_flag_change(installation_changes, "installation_completed")
        if completed_change is True:
            on_installation_completed(order, session)
        elif completed_change is False:
            on_installation_uncompleted(order, session)
    session.add(order)
    session.commit()
    session.refresh(order)
    items = session.exec(
        select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.sort_order)
    ).all()
    return build_order_response(order, list(items), session)


@router.post("/{order_id}/send-payment-link", response_model=OrderSendPaymentLinkResponse)
async def send_order_payment_link(
    order_id: int,
    data: Optional[OrderSendPaymentLinkRequest] = Body(default=None),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Send an external payment URL to the customer by email or SMS."""
    req = data or OrderSendPaymentLinkRequest(channel="sms")
    channel = (req.channel or "").strip().lower()
    if channel not in ("email", "sms"):
        raise HTTPException(status_code=400, detail="channel must be 'email' or 'sms'")

    order = session.exec(select(Order).where(Order.id == order_id)).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if not order.customer_id:
        raise HTTPException(status_code=400, detail="Order must be associated with a customer")

    customer = session.exec(select(Customer).where(Customer.id == order.customer_id)).first()
    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")

    # For add-ons, get parent's quote for lead_id
    quote = None
    if order.quote_id:
        quote = session.exec(select(Quote).where(Quote.id == order.quote_id)).first()
    elif order.parent_order_id:
        parent = session.get(Order, order.parent_order_id)
        if parent and parent.quote_id:
            quote = session.exec(select(Quote).where(Quote.id == parent.quote_id)).first()
    lead_id = quote.lead_id if quote else None
    company_settings = session.exec(select(CompanySettings).limit(1)).first()
    raw_url = resolve_payment_url(
        req.payment_url,
        order.payment_link_url,
        company_settings,
    )
    try:
        payment_url = validate_payment_url(raw_url)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    if req.save_link_on_order:
        order.payment_link_url = payment_url
        session.add(order)

    template_ctx = payment_link_template_context(order, payment_url)
    custom_body = (req.body or "").strip()

    if channel == "sms":
        to_phone = resolve_sms_to_phone(
            session,
            customer,
            explicit_to=(req.to_phone or "").strip() or None,
            lead_id=lead_id,
        )
        if not to_phone:
            raise HTTPException(
                status_code=400,
                detail="No phone number; set to_phone, add a phone on the customer, or ensure the quote's lead has a phone.",
            )

        if custom_body:
            sms_body = custom_body
        elif req.template_id:
            template = session.get(SmsTemplate, req.template_id)
            if not template:
                raise HTTPException(status_code=404, detail="SMS template not found")
            sms_body = render_sms_template(
                template,
                customer,
                user=current_user,
                company_settings=company_settings,
                extra_context=template_ctx,
            )
        else:
            sms_body = default_payment_sms_body(order, payment_url)

        try:
            assert_payment_message_links(sms_body, payment_url)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

        success, sid, error = send_sms(to_phone, sms_body)
        if not success:
            if is_unsubscribed_recipient_error(error):
                customer.automated_reminder_outreach_opt_out = True
                session.add(customer)
                session.commit()
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Recipient has unsubscribed from SMS (Twilio 21610). "
                        "Customer has been opted out from automated reminder outreach."
                    ),
                )
            raise HTTPException(status_code=500, detail=error or "Failed to send SMS")

        from_phone = (os.getenv("TWILIO_PHONE_NUMBER") or "").strip()
        now = datetime.utcnow()
        session.add(
            SmsMessage(
                customer_id=customer.id,
                lead_id=lead_id,
                direction=SmsDirection.SENT,
                from_phone=from_phone,
                to_phone=normalize_phone(to_phone),
                body=sms_body,
                twilio_sid=sid,
                sent_at=now,
                created_by_id=current_user.id,
            )
        )
        session.add(
            Activity(
                customer_id=customer.id,
                activity_type=ActivityType.SMS_SENT,
                notes=f"Payment link for order {order.order_number} sent by SMS to {to_phone}\n{sms_body}",
                created_by_id=current_user.id,
            )
        )
    else:
        to_email = (req.to_email or "").strip() or (customer.email or "").strip()
        if not to_email:
            raise HTTPException(status_code=400, detail="Recipient email is required")

        if not is_email_configured(current_user.id):
            raise HTTPException(status_code=400, detail="Email not configured for your user account")

        subject = (req.subject or "").strip()
        body_html: Optional[str] = None
        body_text: Optional[str] = None

        if custom_body:
            if custom_body.lstrip().startswith("<"):
                body_html = custom_body
            else:
                body_html = "<p>" + escape(custom_body).replace("\n", "<br>\n") + "</p>"

        if req.template_id and not custom_body:
            template = session.get(EmailTemplate, req.template_id)
            if not template:
                raise HTTPException(status_code=404, detail="Email template not found")
            rendered_subject, rendered_body_html = render_email_template(
                template, customer, custom_variables=template_ctx
            )
            if not subject:
                subject = rendered_subject
            if not body_html:
                body_html = rendered_body_html

        if not subject:
            subject = default_payment_email_subject(order)
        if not body_html:
            body_html = default_payment_email_html(order, payment_url)
        body_text = _html_to_plain(body_html) if body_html else None

        try:
            assert_payment_message_links(f"{subject}\n{body_html or ''}", payment_url)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

        success, message_id, error, sent_html, sent_text = await asyncio.to_thread(
            send_email,
            to_email=to_email,
            subject=subject,
            body_html=body_html,
            body_text=body_text,
            user_id=current_user.id,
            customer_number=customer.customer_number,
        )
        if not success:
            raise HTTPException(status_code=500, detail=error or "Failed to send email")

        final_html = sent_html or body_html
        final_text = sent_text if sent_text is not None else body_text
        session.add(
            Email(
                customer_id=customer.id,
                message_id=message_id,
                direction=EmailDirection.SENT,
                from_email=current_user.email,
                to_email=to_email,
                subject=subject,
                body_html=final_html,
                body_text=final_text,
                sent_at=datetime.utcnow(),
                created_by_id=current_user.id,
                thread_id=str(uuid.uuid4()),
            )
        )
        session.add(
            Activity(
                customer_id=customer.id,
                activity_type=ActivityType.EMAIL_SENT,
                notes=build_activity_email_notes(
                    f"Payment link for order {order.order_number} sent to {to_email}",
                    subject,
                    final_text,
                    final_html,
                ),
                created_by_id=current_user.id,
            )
        )

    record_order_audit_event(
        session,
        event_type=CustomerHistoryEventType.ORDER_PAYMENT_LINK_SENT.value,
        title="Payment Link Sent",
        description=f"Payment link for order {order.order_number} sent by {channel}",
        order=order,
        metadata={
            "channel": channel,
            "order_number": order.order_number,
            "payment_url": payment_url,
        },
        created_by_id=current_user.id,
    )
    session.commit()

    return OrderSendPaymentLinkResponse(
        message="Payment link sent successfully",
        channel=channel,
    )


@router.post("/{order_id}/send-review-request", response_model=OrderSendReviewRequestResponse)
async def send_order_review_request(
    order_id: int,
    data: Optional[OrderSendReviewRequestRequest] = Body(default=None),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Send post-install review request to customer immediately and mark staff reminder acted."""
    req = data or OrderSendReviewRequestRequest()
    channel = (req.channel or "").strip().lower()
    if channel not in ("email", "sms"):
        raise HTTPException(status_code=400, detail="channel must be 'email' or 'sms'")

    order = session.exec(select(Order).where(Order.id == order_id)).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if not order.installation_completed:
        raise HTTPException(status_code=400, detail="Installation must be marked completed first")
    if not order.customer_id:
        raise HTTPException(status_code=400, detail="Order must be associated with a customer")

    create_review_reminder(order, session)
    success, error = send_review_request_to_customer(
        order,
        session,
        actor_user=current_user,
        force=True,
        channel=channel,
        use_returning_template=req.use_returning_template,
    )
    if not success:
        session.rollback()
        raise HTTPException(status_code=400, detail=error or "Failed to send review request")

    now = datetime.utcnow()
    open_reminder = session.exec(
        select(Reminder).where(
            Reminder.order_id == order.id,
            Reminder.reminder_type == ReminderType.REQUEST_REVIEW,
            Reminder.dismissed_at.is_(None),
            Reminder.acted_upon_at.is_(None),
        )
    ).first()
    if open_reminder:
        open_reminder.acted_upon_at = now
        session.add(open_reminder)

    session.commit()
    session.refresh(order)

    return OrderSendReviewRequestResponse(
        success=True,
        channel=order.review_request_customer_channel,
        staff_reminder_acted=open_reminder is not None,
        message="Review request sent successfully",
    )


@router.get("/{order_id}/invoice/deposit-pdf")
async def get_deposit_paid_invoice_pdf(
    order_id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Download Deposit Paid invoice PDF. Requires deposit_paid or paid_in_full."""
    order = session.exec(select(Order).where(Order.id == order_id)).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if not order.invoice_number:
        raise HTTPException(status_code=404, detail="No invoice yet. Mark deposit or paid in full first.")
    if not order.deposit_paid and not order.paid_in_full:
        raise HTTPException(status_code=400, detail="Deposit or paid in full required to download this invoice.")
    if not order.customer_id:
        raise HTTPException(status_code=400, detail="Order has no customer.")
    customer = session.get(Customer, order.customer_id)
    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")
    items = list(session.exec(select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.sort_order)).all())
    company_settings = session.exec(select(CompanySettings).limit(1)).first()
    try:
        pdf_buffer = generate_deposit_paid_invoice_pdf(order, customer, items, company_settings, session)
        pdf_content = pdf_buffer.read()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error generating PDF: {str(e)}")
    safe_name = re.sub(r'[<>:"/\\|?*]', '_', customer.name or "Customer").strip()
    safe_name = re.sub(r'\s+', '_', safe_name)
    inv_display = f"{order.invoice_number}-1" if order.invoice_number else order.invoice_number or ""
    filename = f"Invoice_Deposit_{inv_display}_{safe_name}.pdf"
    record_order_audit_event(
        session,
        event_type=CustomerHistoryEventType.ORDER_INVOICE_ACTION.value,
        title="Deposit Invoice Accessed",
        description=f"Deposit invoice for order {order.order_number} was generated",
        order=order,
        metadata={
            "action": "deposit_invoice_accessed",
            "invoice_type": "deposit",
            "invoice_number": order.invoice_number,
        },
        created_by_id=current_user.id,
    )
    session.commit()
    return Response(
        content=pdf_content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/{order_id}/invoice/paid-in-full-pdf")
async def get_paid_in_full_invoice_pdf(
    order_id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Download Paid in Full invoice PDF. Requires paid_in_full."""
    order = session.exec(select(Order).where(Order.id == order_id)).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if not order.invoice_number:
        raise HTTPException(status_code=404, detail="No invoice yet. Mark paid in full first.")
    if not order.paid_in_full:
        raise HTTPException(status_code=400, detail="Paid in full required to download this invoice.")
    if not order.customer_id:
        raise HTTPException(status_code=400, detail="Order has no customer.")
    customer = session.get(Customer, order.customer_id)
    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")
    items = list(session.exec(select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.sort_order)).all())
    company_settings = session.exec(select(CompanySettings).limit(1)).first()
    try:
        pdf_buffer = generate_paid_in_full_invoice_pdf(order, customer, items, company_settings, session)
        pdf_content = pdf_buffer.read()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error generating PDF: {str(e)}")
    safe_name = re.sub(r'[<>:"/\\|?*]', '_', customer.name or "Customer").strip()
    safe_name = re.sub(r'\s+', '_', safe_name)
    inv_display = f"{order.invoice_number}-2" if order.invoice_number else order.invoice_number or ""
    filename = f"Invoice_PaidInFull_{inv_display}_{safe_name}.pdf"
    record_order_audit_event(
        session,
        event_type=CustomerHistoryEventType.ORDER_INVOICE_ACTION.value,
        title="Paid in Full Invoice Accessed",
        description=f"Paid in full invoice for order {order.order_number} was generated",
        order=order,
        metadata={
            "action": "paid_in_full_invoice_accessed",
            "invoice_type": "paid_in_full",
            "invoice_number": order.invoice_number,
        },
        created_by_id=current_user.id,
    )
    session.commit()
    return Response(
        content=pdf_content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/{order_id}/push-to-xero")
async def push_to_xero(
    order_id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Push invoice to XERO via Make.com webhook."""
    order = session.exec(select(Order).where(Order.id == order_id)).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if not order.invoice_number:
        raise HTTPException(status_code=400, detail="No invoice yet. Mark deposit or paid in full first.")
    if not order.customer_id:
        raise HTTPException(status_code=400, detail="Order has no customer.")
    customer = session.get(Customer, order.customer_id)
    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")
    order_items = list(
        session.exec(
            select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.sort_order)
        ).all()
    )
    result = push_order_invoice_to_make(order, customer, order_items, session)
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("error", "Failed to push to XERO"))
    record_order_audit_event(
        session,
        event_type=CustomerHistoryEventType.ORDER_XERO_PUSHED.value,
        title="Order Pushed to XERO",
        description=f"Order {order.order_number} was pushed to XERO",
        order=order,
        metadata={
            "invoice_number": order.invoice_number,
            "xero_invoice_id": result.get("xero_invoice_id") or order.xero_invoice_id,
        },
        created_by_id=current_user.id,
    )
    session.commit()
    return result


@router.post("/{order_id}/access-sheet/send", response_model=AccessSheetSendResponse)
async def send_access_sheet(
    order_id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Create or get access sheet link for order. Returns URL for staff to copy or email."""
    order = session.exec(select(Order).where(Order.id == order_id)).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    # Get or create AccessSheetRequest
    req = session.exec(
        select(AccessSheetRequest)
        .where(AccessSheetRequest.order_id == order_id)
        .order_by(AccessSheetRequest.created_at.desc())
        .limit(1)
    ).first()

    if not req:
        token = secrets.token_urlsafe(32)
        req = AccessSheetRequest(
            order_id=order_id,
            access_token=token,
            sent_at=datetime.utcnow(),
        )
        session.add(req)
        session.commit()
        session.refresh(req)
    else:
        # Update sent_at if not set
        if not req.sent_at:
            req.sent_at = datetime.utcnow()
            session.add(req)
            session.commit()

    access_sheet_url = f"{_frontend_base_url()}/access-sheet/{req.access_token}"
    record_order_audit_event(
        session,
        event_type=CustomerHistoryEventType.ORDER_ACCESS_SHEET_SENT.value,
        title="Access Sheet Sent",
        description=f"Access sheet link was prepared for order {order.order_number}",
        order=order,
        metadata={"access_sheet_url": access_sheet_url},
        created_by_id=current_user.id,
    )
    session.commit()

    return AccessSheetSendResponse(
        access_sheet_url=access_sheet_url,
        access_token=req.access_token,
    )


@router.delete("/{order_id}/access-sheet", status_code=204)
async def undo_access_sheet(
    order_id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Remove the access sheet for an order (revokes link and clears any answers)."""
    order = session.exec(select(Order).where(Order.id == order_id)).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    requests = session.exec(
        select(AccessSheetRequest).where(AccessSheetRequest.order_id == order_id)
    ).all()
    if not requests:
        raise HTTPException(status_code=404, detail="Access sheet not found")

    was_completed = any(req.completed_at is not None for req in requests)
    for req in requests:
        session.delete(req)

    record_order_audit_event(
        session,
        event_type=CustomerHistoryEventType.ORDER_ACCESS_SHEET_UNDONE.value,
        title="Access Sheet Undone",
        description=(
            f"Access sheet for order {order.order_number} was undone"
            + (" (including submitted answers)" if was_completed else "")
        ),
        order=order,
        metadata={"was_completed": was_completed},
        created_by_id=current_user.id,
    )
    session.commit()
    return Response(status_code=204)


def _build_customer_address(customer: Customer) -> str:
    """Build full address string from customer fields."""
    parts = []
    if customer.address_line1:
        parts.append(customer.address_line1)
    if customer.address_line2:
        parts.append(customer.address_line2)
    if customer.city:
        parts.append(customer.city)
    if customer.county:
        parts.append(customer.county)
    if customer.postcode:
        parts.append(customer.postcode)
    if customer.country:
        parts.append(customer.country)
    return ", ".join(parts) if parts else ""


def _customer_has_full_address(customer: Customer) -> bool:
    """True when line 1, city, and postcode are all non-empty after strip."""
    line1 = (customer.address_line1 or "").strip()
    city = (customer.city or "").strip()
    postcode = (customer.postcode or "").strip()
    return bool(line1 and city and postcode)


def _order_has_address_for_production(order: Order, customer: Customer) -> bool:
    """True when order has a valid address for production (CRM or alternate delivery)."""
    is_collection = (
        getattr(order, "fulfillment_method", QuoteFulfillmentMethod.DELIVERY)
        == QuoteFulfillmentMethod.COLLECTION
    )
    if is_collection:
        return True
    if getattr(order, "use_alternate_delivery_address", False):
        return has_full_delivery_address(order)
    return _customer_has_full_address(customer)


@router.post("/{order_id}/send-to-production")
async def send_to_production(
    order_id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Send order to production app as a work order. Requires PRODUCTION_APP_API_URL and PRODUCTION_APP_API_KEY."""
    base_url = (os.getenv("PRODUCTION_APP_API_URL") or "").strip().rstrip("/")
    api_key = (os.getenv("PRODUCTION_APP_API_KEY") or "").strip()
    if not base_url or not api_key:
        raise HTTPException(
            status_code=500,
            detail="Production app not configured. Set PRODUCTION_APP_API_URL and PRODUCTION_APP_API_KEY.",
        )

    order = session.exec(select(Order).where(Order.id == order_id)).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if not order.customer_id:
        raise HTTPException(status_code=400, detail="Order has no customer.")
    customer = session.get(Customer, order.customer_id)
    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")

    if not order.deposit_paid and not order.paid_in_full:
        raise HTTPException(
            status_code=400,
            detail="Mark deposit paid or paid in full on the order before sending to production.",
        )
    is_collection = (
        getattr(order, "fulfillment_method", QuoteFulfillmentMethod.DELIVERY)
        == QuoteFulfillmentMethod.COLLECTION
    )
    if not is_collection and not _order_has_address_for_production(order, customer):
        raise HTTPException(
            status_code=400,
            detail=(
                "Customer must have address line 1, city, and postcode, or set a complete "
                "delivery location on the order before sending to production."
            ),
        )

    order_items = list(
        session.exec(
            select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.sort_order)
        ).all()
    )

    items_payload = []
    for item in order_items:
        product = None
        if item.product_id:
            product = session.get(Product, item.product_id)
        install_hours = float(product.installation_hours) if product and product.installation_hours else 0
        number_of_boxes = product.boxes_per_product if product and product.boxes_per_product is not None else 0
        line = {
            "product_name": product.name if product else item.description,
            "description": item.description,
            "quantity": float(item.quantity),
            "unit_price": float(item.unit_price),
            "install_hours": install_hours,
            "number_of_boxes": int(number_of_boxes),
        }
        item_line_type = getattr(item, "line_type", None)
        if item_line_type is not None:
            line["line_type"] = (
                item_line_type.value if hasattr(item_line_type, "value") else str(item_line_type)
            )
        # Production finished-product id (from push-to-sales); preferred over name match for BOM.
        if product and product.production_product_id is not None:
            line["product_id"] = int(product.production_product_id)
        items_payload.append(line)

    delivery_install_ex_vat, delivery_install_label = sum_delivery_install_ex_vat(order_items)

    use_alternate = getattr(order, "use_alternate_delivery_address", False) and not is_collection
    if use_alternate:
        routing_address = build_delivery_address(order)
        routing_postcode = order.delivery_postcode or ""
        routing_what3words = (getattr(order, "delivery_what3words", None) or "").strip() or None
    else:
        routing_address = _build_customer_address(customer)
        routing_postcode = customer.postcode or ""
        routing_what3words = (getattr(customer, "what3words", None) or "").strip() or None

    production_notes = order.notes or ""
    delivery_notes = (getattr(order, "delivery_location_notes", None) or "").strip()
    if delivery_notes:
        notes_prefix = f"Delivery location notes: {delivery_notes}"
        production_notes = (
            f"{production_notes}\n\n{notes_prefix}".strip()
            if production_notes.strip()
            else notes_prefix
        )

    payload = {
        "order_number": order.order_number,
        "order_id": order.id,
        "fulfillment_method": getattr(
            order, "fulfillment_method", QuoteFulfillmentMethod.DELIVERY
        ).value.lower(),
        "customer_name": customer.name,
        "customer_postcode": routing_postcode,
        "customer_address": routing_address,
        "customer_email": customer.email or "",
        "customer_phone": customer.phone or "",
        "items": items_payload,
        "total_amount": float(order.total_amount),
        "currency": order.currency,
        "installation_booked": order.installation_booked,
        "created_at": order.created_at.isoformat() if order.created_at else None,
        "notes": production_notes,
        "deposit_paid": bool(order.deposit_paid),
        "balance_paid": bool(order.balance_paid),
        "paid_in_full": bool(order.paid_in_full),
        "deposit_amount": float(order.deposit_amount),
        "balance_amount": float(order.balance_amount),
        "invoice_number": order.invoice_number,
    }
    if delivery_install_ex_vat is not None:
        payload["delivery_install_ex_vat"] = float(delivery_install_ex_vat)
    if delivery_install_label:
        payload["delivery_install_label"] = delivery_install_label
    if routing_what3words:
        payload["what3words"] = routing_what3words
    if use_alternate:
        payload["address_is_delivery_location"] = True
        payload["delivery_location_notes"] = delivery_notes
        payload["crm_customer_address"] = _build_customer_address(customer)
        crm_what3words = (getattr(customer, "what3words", None) or "").strip() or None
        if crm_what3words:
            payload["crm_what3words"] = crm_what3words
    if not is_collection:
        settings = session.exec(select(CompanySettings).limit(1)).first()
        factory_pc = (settings.postcode if settings else None) or ""
        distance_miles, travel_one_way = resolve_order_route_metrics(
            factory_postcode=factory_pc,
            customer_postcode=routing_postcode,
            travel_time_hours_one_way=order.travel_time_hours_one_way,
            distance_miles_one_way=getattr(order, "distance_miles_one_way", None),
            average_speed_mph=getattr(settings, "average_speed_mph", None) if settings else None,
            session=session,
        )
        if distance_miles is not None:
            payload["distance_miles_one_way"] = float(distance_miles)
            if getattr(order, "distance_miles_one_way", None) is None:
                order.distance_miles_one_way = Decimal(str(distance_miles))
                session.add(order)
        if travel_one_way is not None:
            payload["travel_time_hours_round_trip"] = float(travel_one_way) * 2.0
            if order.travel_time_hours_one_way is None:
                order.travel_time_hours_one_way = Decimal(str(travel_one_way))
                session.add(order)

    url = f"{base_url}/api/webhooks/work-orders"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(url, json=payload, headers=headers)
            response.raise_for_status()
            data = response.json() if response.content else {}
            record_order_audit_event(
                session,
                event_type=CustomerHistoryEventType.ORDER_SENT_TO_PRODUCTION.value,
                title="Order Sent to Production",
                description=f"Order {order.order_number} was sent to production",
                order=order,
                metadata={"production_response": data or None},
                created_by_id=current_user.id,
            )
            session.commit()
            sent_at, sent_by_id, sent_by_name = _get_latest_production_send(order.id, session)
            return {
                "success": True,
                "message": "Order sent to production",
                "sent_to_production_at": sent_at,
                "sent_to_production_by_id": sent_by_id,
                "sent_to_production_by_name": sent_by_name,
                **data,
            }
    except httpx.HTTPStatusError as e:
        detail = "Production app rejected the request"
        try:
            err_body = e.response.json()
            if "detail" in err_body:
                detail = str(err_body["detail"])
        except Exception:
            pass
        raise HTTPException(status_code=502, detail=detail)
    except httpx.RequestError as e:
        raise HTTPException(status_code=502, detail=f"Failed to reach production app: {str(e)}")
