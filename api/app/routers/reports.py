"""
Sales reports API - JSON and PDF endpoints.
"""
import csv
import io
from collections import defaultdict
from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from sqlalchemy import and_, or_
from sqlmodel import Session, select, func
from app.database import get_session
from app.auth import get_current_user
from app.db_utils import scalar_int
from app.date_ranges import ResolvedDateRange, previous_equal_range, resolve_date_range
from app.models import (
    Lead, LeadStatus, LeadSource, LeadType, Customer,
    Quote, QuoteStatus, QuoteDiscount, QuoteItem, Order, OrderItem, Product,
    User, CompanySettings, FacebookAdvertProfile,
    OpportunityStage,
)
from app.schemas import (
    PipelineValueReport, PipelineValueStageItem,
    SourcePerformanceReport, SourcePerformanceItem,
    FacebookLeadConversionReport, FacebookLeadConversionSummary,
    FacebookLeadConversionBreakdownItem, FacebookLeadConversionRow,
    CloserPerformanceReport, CloserPerformanceItem,
    QuoteEngagementReport,
    SalesReport,
    SalesReportMetricBlock,
    SalesReportOrderRow,
    SalesReportPeriodMetrics,
    DiscountUsageReport,
    DiscountUsageSummary,
    DiscountUsageRow,
)
from app.stats_exclusion import lead_counts_toward_stats, quote_counts_toward_stats
from app.commission_turnover import order_recognised_turnover, quote_recognised_turnover
from app.report_pdf_service import (
    generate_pipeline_value_pdf,
    generate_source_performance_pdf,
    generate_facebook_lead_conversion_pdf,
    generate_closer_performance_pdf,
    generate_quote_engagement_pdf,
    generate_sales_report_pdf,
    generate_discount_usage_pdf,
)
from datetime import datetime
from decimal import Decimal
from typing import List, Optional, Tuple

router = APIRouter(prefix="/api/reports", tags=["reports"])
UNKNOWN_ADVERT_PROFILE_NAME = "Unknown / Not tagged"
UNKNOWN_PRODUCT_TYPE_NAME = "Unknown / uncategorised"


def _get_company_name(session: Session) -> str:
    """Get company name from settings for report header."""
    stmt = select(CompanySettings).limit(1)
    cs = session.exec(stmt).first()
    return (cs.trading_name or cs.company_name or "LeadLock") if cs else "LeadLock"


def _get_company_settings(session: Session) -> Optional[CompanySettings]:
    stmt = select(CompanySettings).limit(1)
    return session.exec(stmt).first()


def _enum_value(value, default: str = "Unknown") -> str:
    if value is None:
        return default
    return value.value if hasattr(value, "value") else str(value)


def _decimal_or_zero(value: Optional[Decimal]) -> Decimal:
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _batch_quote_items_by_quote_id(
    session: Session,
    quote_ids: set[int] | list[int],
) -> dict[int, list[QuoteItem]]:
    ids = [int(qid) for qid in quote_ids if qid is not None]
    if not ids:
        return {}
    items = session.exec(select(QuoteItem).where(QuoteItem.quote_id.in_(ids))).all()
    by_quote: dict[int, list[QuoteItem]] = defaultdict(list)
    for item in items:
        by_quote[int(item.quote_id)].append(item)
    return by_quote


def _quote_turnover_amount(
    quote: Quote,
    items_by_quote_id: dict[int, list[QuoteItem]],
    session: Session,
) -> Decimal:
    items = items_by_quote_id.get(int(quote.id), []) if quote.id is not None else []
    return quote_recognised_turnover(quote, items, session)


def _order_turnover_amount(
    order: Order,
    quote: Optional[Quote],
    items_by_quote_id: dict[int, list[QuoteItem]],
    session: Session,
) -> Decimal:
    if quote is None:
        return _decimal_or_zero(order.total_amount)
    items = items_by_quote_id.get(int(quote.id), []) if quote.id is not None else []
    return order_recognised_turnover(order, quote, items, session)


def _average_days_to_convert(rows: list[FacebookLeadConversionRow]) -> float:
    values = [
        row.days_to_convert
        for row in rows
        if row.converted_in_period and row.days_to_convert is not None
    ]
    return round(sum(values) / len(values), 1) if values else 0.0


def _in_resolved_range(value: datetime, resolved_range: ResolvedDateRange) -> bool:
    if resolved_range.period == "all":
        return True
    return resolved_range.start <= value <= resolved_range.end


def _order_accepted_at(order: Order, quote: Optional[Quote]) -> datetime:
    """Acceptance date for an order: quote.accepted_at, else order.created_at."""
    if quote is not None and quote.accepted_at is not None:
        return quote.accepted_at
    return order.created_at


def _rate_or_zero(numerator: int, denominator: int) -> float:
    return round((numerator / denominator * 100), 1) if denominator else 0.0


def _derive_product_type(
    lead: Lead,
    orders: list[Order],
    items_by_order_id: dict[int, list[OrderItem]],
    products_by_id: dict[int, Product],
) -> str:
    product_categories: set[str] = set()
    saw_custom_line = False
    for order in orders:
        if order.id is None:
            continue
        for item in items_by_order_id.get(order.id, []):
            if item.product_id:
                product = products_by_id.get(item.product_id)
                if product and product.category:
                    product_categories.add(_enum_value(product.category))
            elif item.description:
                saw_custom_line = True

    if len(product_categories) == 1:
        return next(iter(product_categories))
    if len(product_categories) > 1:
        return "Mixed"

    lead_type = _enum_value(lead.lead_type, "")
    if lead_type and lead_type != LeadType.UNKNOWN.value:
        return lead_type

    if lead.product_interest and lead.product_interest.strip():
        return lead.product_interest.strip()

    if saw_custom_line:
        return "Custom / uncategorised"

    return UNKNOWN_PRODUCT_TYPE_NAME


def _build_facebook_lead_conversion_breakdown(
    rows: list[FacebookLeadConversionRow],
    attribute_name: str,
) -> list[FacebookLeadConversionBreakdownItem]:
    grouped_rows: dict[str, list[FacebookLeadConversionRow]] = defaultdict(list)
    for row in rows:
        grouped_rows[getattr(row, attribute_name)].append(row)

    items: list[FacebookLeadConversionBreakdownItem] = []
    for name, group_rows in grouped_rows.items():
        leads_count = sum(1 for row in group_rows if row.created_in_period)
        converted_leads = sum(1 for row in group_rows if row.converted_in_period)
        cohort_converted_leads = sum(1 for row in group_rows if row.created_in_period and row.converted)
        period_conversion_rate = _rate_or_zero(converted_leads, leads_count)
        cohort_conversion_rate = _rate_or_zero(cohort_converted_leads, leads_count)
        total_orders = sum(row.order_count for row in group_rows if row.converted_in_period)
        total_revenue = sum(
            (_decimal_or_zero(row.order_amount) for row in group_rows if row.converted_in_period),
            Decimal("0"),
        )
        average_order_value = (total_revenue / total_orders) if total_orders else Decimal("0")
        items.append(FacebookLeadConversionBreakdownItem(
            name=name,
            leads_count=leads_count,
            converted_leads=converted_leads,
            conversion_rate=period_conversion_rate,
            period_conversion_rate=period_conversion_rate,
            cohort_conversion_rate=cohort_conversion_rate,
            cohort_converted_leads=cohort_converted_leads,
            total_orders=total_orders,
            total_revenue=total_revenue,
            average_order_value=average_order_value,
            average_days_to_convert=_average_days_to_convert(group_rows),
        ))

    items.sort(key=lambda item: (item.leads_count, item.total_revenue), reverse=True)
    return items


def _empty_facebook_lead_conversion_report(
    resolved_range: ResolvedDateRange,
) -> FacebookLeadConversionReport:
    return FacebookLeadConversionReport(
        period=resolved_range.period,
        start_date=resolved_range.start,
        end_date=resolved_range.end,
        generated_at=datetime.utcnow(),
        summary=FacebookLeadConversionSummary(
            total_facebook_leads=0,
            converted_leads=0,
            conversion_rate=0.0,
            period_conversion_rate=0.0,
            cohort_conversion_rate=0.0,
            cohort_converted_leads=0,
            total_orders=0,
            total_order_revenue=Decimal("0"),
            average_order_value=Decimal("0"),
            average_days_to_convert=0.0,
            unknown_advert_profile_leads=0,
            won_without_order_leads=0,
        ),
        advert_breakdown=[],
        product_type_breakdown=[],
        rows=[],
    )


def _build_facebook_lead_conversion_report(
    session: Session,
    resolved_range: ResolvedDateRange,
) -> FacebookLeadConversionReport:
    lead_stmt = select(Lead).where(Lead.lead_source == LeadSource.FACEBOOK, lead_counts_toward_stats())
    if resolved_range.period != "all":
        accepted_expr = func.coalesce(Quote.accepted_at, Order.created_at)
        accepted_lead_ids = (
            select(Quote.lead_id)
            .join(Order, Order.quote_id == Quote.id)
            .where(Quote.lead_id.is_not(None))
            .where(accepted_expr >= resolved_range.start)
            .where(accepted_expr <= resolved_range.end)
        )
        lead_stmt = lead_stmt.where(
            or_(
                and_(
                    Lead.created_at >= resolved_range.start,
                    Lead.created_at <= resolved_range.end,
                ),
                Lead.id.in_(accepted_lead_ids),
            )
        )

    leads = list(session.exec(lead_stmt.order_by(Lead.created_at.desc())).all())
    if not leads:
        return _empty_facebook_lead_conversion_report(resolved_range)

    lead_ids = [lead.id for lead in leads if lead.id is not None]
    quotes = list(session.exec(select(Quote).where(Quote.lead_id.in_(lead_ids))).all()) if lead_ids else []
    quote_by_id = {quote.id: quote for quote in quotes if quote.id is not None}

    quotes_by_lead_id: dict[int, list[Quote]] = defaultdict(list)
    for quote in quotes:
        if quote.lead_id is not None:
            quotes_by_lead_id[quote.lead_id].append(quote)

    quote_ids = [quote.id for quote in quotes if quote.id is not None]
    items_by_quote_id = _batch_quote_items_by_quote_id(session, quote_ids)
    orders = list(session.exec(select(Order).where(Order.quote_id.in_(quote_ids))).all()) if quote_ids else []

    orders_by_quote_id: dict[int, list[Order]] = defaultdict(list)
    for order in orders:
        orders_by_quote_id[order.quote_id].append(order)

    order_ids = [order.id for order in orders if order.id is not None]
    order_items = list(session.exec(select(OrderItem).where(OrderItem.order_id.in_(order_ids))).all()) if order_ids else []
    items_by_order_id: dict[int, list[OrderItem]] = defaultdict(list)
    for item in order_items:
        items_by_order_id[item.order_id].append(item)

    product_ids = sorted({item.product_id for item in order_items if item.product_id is not None})
    products = list(session.exec(select(Product).where(Product.id.in_(product_ids))).all()) if product_ids else []
    products_by_id = {product.id: product for product in products if product.id is not None}

    advert_profile_ids = sorted({lead.facebook_advert_profile_id for lead in leads if lead.facebook_advert_profile_id is not None})
    advert_profiles = (
        list(session.exec(select(FacebookAdvertProfile).where(FacebookAdvertProfile.id.in_(advert_profile_ids))).all())
        if advert_profile_ids else []
    )
    advert_profiles_by_id = {profile.id: profile for profile in advert_profiles if profile.id is not None}

    rows: list[FacebookLeadConversionRow] = []
    for lead in leads:
        if lead.id is None:
            continue

        lead_quotes = sorted(
            quotes_by_lead_id.get(lead.id, []),
            key=lambda quote: (quote.created_at, quote.id or 0),
        )

        lead_orders: list[Order] = []
        for quote in lead_quotes:
            if quote.id is not None:
                lead_orders.extend(sorted(
                    orders_by_quote_id.get(quote.id, []),
                    key=lambda order: (order.created_at, order.id or 0),
                ))

        created_in_period = _in_resolved_range(lead.created_at, resolved_range)

        in_period_orders: list[Order] = []
        for order in lead_orders:
            quote = quote_by_id.get(order.quote_id)
            if _in_resolved_range(_order_accepted_at(order, quote), resolved_range):
                in_period_orders.append(order)
        in_period_orders.sort(
            key=lambda order: (
                _order_accepted_at(order, quote_by_id.get(order.quote_id)),
                order.id or 0,
            )
        )

        converted = bool(lead_orders)
        converted_in_period = bool(in_period_orders)

        # Period metrics use in-period acceptances; display falls back to earliest overall order.
        period_orders = in_period_orders
        display_orders = period_orders if period_orders else lead_orders
        primary_order = display_orders[0] if display_orders else None
        latest_quote = lead_quotes[-1] if lead_quotes else None
        primary_quote = quote_by_id.get(primary_order.quote_id) if primary_order else latest_quote

        order_total = None
        if converted_in_period:
            order_total = sum(
                (
                    _order_turnover_amount(
                        order,
                        quote_by_id.get(order.quote_id),
                        items_by_quote_id,
                        session,
                    )
                    for order in period_orders
                ),
                Decimal("0"),
            )
        elif created_in_period and converted:
            order_total = sum(
                (
                    _order_turnover_amount(
                        order,
                        quote_by_id.get(order.quote_id),
                        items_by_quote_id,
                        session,
                    )
                    for order in lead_orders
                ),
                Decimal("0"),
            )
        order_count = (
            len(period_orders) if converted_in_period
            else (len(lead_orders) if created_in_period and converted else 0)
        )

        accepted_at = None
        days_to_convert = None
        if converted_in_period and primary_order:
            accepted_at = _order_accepted_at(primary_order, quote_by_id.get(primary_order.quote_id))
            days_to_convert = round((accepted_at - lead.created_at).total_seconds() / 86400, 1)
        elif primary_order:
            accepted_at = _order_accepted_at(primary_order, quote_by_id.get(primary_order.quote_id))

        advert_profile_name = UNKNOWN_ADVERT_PROFILE_NAME
        if lead.facebook_advert_profile_id is not None:
            advert_profile = advert_profiles_by_id.get(lead.facebook_advert_profile_id)
            if advert_profile:
                advert_profile_name = advert_profile.name

        product_orders = period_orders if period_orders else lead_orders
        show_order_details = converted_in_period or (created_in_period and converted)
        rows.append(FacebookLeadConversionRow(
            lead_id=lead.id,
            lead_created_at=lead.created_at,
            accepted_at=accepted_at if show_order_details else None,
            lead_name=lead.name,
            email=lead.email,
            phone=lead.phone,
            postcode=(lead.postcode or "").strip() or None,
            lead_status=_enum_value(lead.status),
            lead_source=_enum_value(lead.lead_source),
            advert_profile_name=advert_profile_name,
            product_interest=lead.product_interest,
            lead_type=_enum_value(lead.lead_type),
            product_type=_derive_product_type(lead, product_orders, items_by_order_id, products_by_id),
            quote_number=primary_quote.quote_number if primary_quote else None,
            order_number=primary_order.order_number if primary_order and show_order_details else None,
            order_created_at=primary_order.created_at if primary_order and show_order_details else None,
            order_amount=order_total if show_order_details else None,
            days_to_convert=days_to_convert,
            converted=converted,
            created_in_period=created_in_period,
            converted_in_period=converted_in_period,
            order_count=order_count,
            won_without_order=(lead.status == LeadStatus.WON and not lead_orders),
        ))

    total_facebook_leads = sum(1 for row in rows if row.created_in_period)
    converted_leads = sum(1 for row in rows if row.converted_in_period)
    cohort_converted_leads = sum(1 for row in rows if row.created_in_period and row.converted)
    period_conversion_rate = _rate_or_zero(converted_leads, total_facebook_leads)
    cohort_conversion_rate = _rate_or_zero(cohort_converted_leads, total_facebook_leads)
    total_orders = sum(row.order_count for row in rows if row.converted_in_period)
    total_order_revenue = sum(
        (_decimal_or_zero(row.order_amount) for row in rows if row.converted_in_period),
        Decimal("0"),
    )
    average_order_value = (total_order_revenue / total_orders) if total_orders else Decimal("0")
    unknown_advert_profile_leads = sum(
        1 for row in rows
        if row.created_in_period and row.advert_profile_name == UNKNOWN_ADVERT_PROFILE_NAME
    )
    won_without_order_leads = sum(1 for row in rows if row.created_in_period and row.won_without_order)

    return FacebookLeadConversionReport(
        period=resolved_range.period,
        start_date=resolved_range.start,
        end_date=resolved_range.end,
        generated_at=datetime.utcnow(),
        summary=FacebookLeadConversionSummary(
            total_facebook_leads=total_facebook_leads,
            converted_leads=converted_leads,
            conversion_rate=period_conversion_rate,
            period_conversion_rate=period_conversion_rate,
            cohort_conversion_rate=cohort_conversion_rate,
            cohort_converted_leads=cohort_converted_leads,
            total_orders=total_orders,
            total_order_revenue=total_order_revenue,
            average_order_value=average_order_value,
            average_days_to_convert=_average_days_to_convert(rows),
            unknown_advert_profile_leads=unknown_advert_profile_leads,
            won_without_order_leads=won_without_order_leads,
        ),
        advert_breakdown=_build_facebook_lead_conversion_breakdown(rows, "advert_profile_name"),
        product_type_breakdown=_build_facebook_lead_conversion_breakdown(rows, "product_type"),
        rows=rows,
    )


# --- Pipeline Value Report ---

@router.get("/pipeline-value", response_model=PipelineValueReport)
async def get_pipeline_value_report(
    session: Session = Depends(get_session),
    current_user=Depends(get_current_user),
    period: Optional[str] = Query(None, description="Period: all, week, month, quarter, year."),
    start_date: Optional[str] = Query(None, description="Custom range start date (YYYY-MM-DD)."),
    end_date: Optional[str] = Query(None, description="Custom range end date (YYYY-MM-DD)."),
):
    """Weighted pipeline by opportunity stage and close probability."""
    resolved_range = resolve_date_range(period=period, start_date=start_date, end_date=end_date, default_period="all")
    quote_filter = Quote.status.in_([
        QuoteStatus.SENT, QuoteStatus.VIEWED, QuoteStatus.ACCEPTED,
        QuoteStatus.REJECTED, QuoteStatus.EXPIRED,
    ])
    if resolved_range.period != "all":
        quote_filter = quote_filter & (Quote.sent_at >= resolved_range.start) & (Quote.sent_at <= resolved_range.end)

    quotes = list(
        session.exec(
            select(Quote)
            .where(quote_filter)
            .where(quote_counts_toward_stats())
            .where(Quote.opportunity_stage.isnot(None))
        ).all()
    )
    items_by_quote_id = _batch_quote_items_by_quote_id(
        session, [q.id for q in quotes if q.id is not None]
    )

    stage_counts: dict = defaultdict(int)
    stage_total: dict = defaultdict(lambda: Decimal("0"))
    stage_weighted: dict = defaultdict(lambda: Decimal("0"))
    for quote in quotes:
        stage = quote.opportunity_stage
        if stage is None:
            continue
        turnover = _quote_turnover_amount(quote, items_by_quote_id, session)
        close_pct = _decimal_or_zero(quote.close_probability) / Decimal("100")
        stage_counts[stage] += 1
        stage_total[stage] += turnover
        stage_weighted[stage] += turnover * close_pct

    stages = []
    total_value = Decimal("0")
    total_weighted = Decimal("0")
    stage_order = [
        OpportunityStage.DISCOVERY, OpportunityStage.CONCEPT, OpportunityStage.QUOTE_SENT,
        OpportunityStage.FOLLOW_UP, OpportunityStage.DECISION_PENDING,
        OpportunityStage.WON, OpportunityStage.LOST,
    ]

    for stage in stage_order:
        if stage not in stage_counts:
            continue
        tv = stage_total[stage]
        wv = stage_weighted[stage]
        stages.append(PipelineValueStageItem(
            stage=stage.value if hasattr(stage, "value") else str(stage),
            count=stage_counts[stage],
            total_value=tv,
            weighted_value=wv,
        ))
        total_value += tv
        total_weighted += wv

    return PipelineValueReport(
        period=resolved_range.period,
        start_date=resolved_range.start,
        end_date=resolved_range.end,
        generated_at=datetime.utcnow(),
        stages=stages,
        total_value=total_value,
        total_weighted_value=total_weighted,
    )


@router.get("/pipeline-value/pdf")
async def get_pipeline_value_pdf(
    session: Session = Depends(get_session),
    current_user=Depends(get_current_user),
    period: Optional[str] = Query(None),
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
):
    """Download Pipeline Value Report as PDF."""
    report = await get_pipeline_value_report(
        session=session,
        current_user=current_user,
        period=period,
        start_date=start_date,
        end_date=end_date,
    )
    data = {
        "period": report.period,
        "start_date": report.start_date,
        "end_date": report.end_date,
        "stages": [s.model_dump() for s in report.stages],
        "total_value": float(report.total_value),
        "total_weighted_value": float(report.total_weighted_value),
    }
    company_settings = _get_company_settings(session)
    company_name = (company_settings.trading_name or company_settings.company_name or "LeadLock") if company_settings else "LeadLock"
    buffer = generate_pipeline_value_pdf(data, company_name, company_settings=company_settings)
    pdf_content = buffer.read()
    fn = f"Pipeline_Value_Report_{datetime.utcnow().strftime('%Y-%m-%d')}.pdf"
    return Response(
        content=pdf_content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{fn}"'},
    )


# --- Source Performance Report ---

@router.get("/source-performance", response_model=SourcePerformanceReport)
async def get_source_performance_report(
    session: Session = Depends(get_session),
    current_user=Depends(get_current_user),
    period: Optional[str] = Query(None),
    start_date: Optional[str] = Query(None, description="Custom range start date (YYYY-MM-DD)."),
    end_date: Optional[str] = Query(None, description="Custom range end date (YYYY-MM-DD)."),
):
    """Leads and conversion by lead_source."""
    resolved_range = resolve_date_range(period=period, start_date=start_date, end_date=end_date, default_period="all")
    date_filter = None
    if resolved_range.period != "all":
        date_filter = (Lead.created_at >= resolved_range.start) & (Lead.created_at <= resolved_range.end)

    stmt = (
        select(Lead.lead_source, func.count(Lead.id).label("cnt"))
        .where(lead_counts_toward_stats())
        .group_by(Lead.lead_source)
    )
    if date_filter:
        stmt = stmt.where(date_filter)
    rows = session.exec(stmt).all()

    sources = []
    total_leads = 0
    for row in rows:
        source_val = row[0]
        source_str = source_val.value if hasattr(source_val, "value") else (str(source_val) if source_val else "Unknown")
        cnt = row[1]

        quoted_stmt = select(func.count(Lead.id)).where(
            Lead.lead_source == source_val,
            lead_counts_toward_stats(),
        ).where(
            Lead.status.in_([LeadStatus.QUOTED, LeadStatus.WON])
        )
        if date_filter:
            quoted_stmt = quoted_stmt.where(date_filter)
        quoted_count = session.exec(quoted_stmt).one()

        won_stmt = select(func.count(Lead.id)).where(
            Lead.lead_source == source_val,
            lead_counts_toward_stats(),
            Lead.status == LeadStatus.WON,
        )
        if date_filter:
            won_stmt = won_stmt.where(date_filter)
        won_count = session.exec(won_stmt).one()

        conversion = (won_count / cnt * 100) if cnt > 0 else 0.0
        sources.append(SourcePerformanceItem(
            source=source_str,
            leads_count=cnt,
            quoted_count=quoted_count,
            won_count=won_count,
            conversion_rate=round(conversion, 1),
        ))
        total_leads += cnt

    sources.sort(key=lambda x: x.leads_count, reverse=True)
    return SourcePerformanceReport(
        period=resolved_range.period,
        start_date=resolved_range.start,
        end_date=resolved_range.end,
        generated_at=datetime.utcnow(),
        sources=sources,
        total_leads=total_leads,
    )


@router.get("/source-performance/pdf")
async def get_source_performance_pdf(
    session: Session = Depends(get_session),
    current_user=Depends(get_current_user),
    period: Optional[str] = Query(None),
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
):
    """Download Source Performance Report as PDF."""
    report = await get_source_performance_report(
        session=session,
        current_user=current_user,
        period=period,
        start_date=start_date,
        end_date=end_date,
    )
    data = {
        "period": report.period,
        "start_date": report.start_date,
        "end_date": report.end_date,
        "sources": [s.model_dump() for s in report.sources],
        "total_leads": report.total_leads,
    }
    company_settings = _get_company_settings(session)
    company_name = (company_settings.trading_name or company_settings.company_name or "LeadLock") if company_settings else "LeadLock"
    buffer = generate_source_performance_pdf(data, company_name, company_settings=company_settings)
    pdf_content = buffer.read()
    fn = f"Source_Performance_Report_{datetime.utcnow().strftime('%Y-%m-%d')}.pdf"
    return Response(
        content=pdf_content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{fn}"'},
    )


# --- Facebook Lead Conversion Report ---

@router.get("/facebook-lead-conversion", response_model=FacebookLeadConversionReport)
async def get_facebook_lead_conversion_report(
    session: Session = Depends(get_session),
    current_user=Depends(get_current_user),
    period: Optional[str] = Query(None),
    start_date: Optional[str] = Query(None, description="Custom range start date (YYYY-MM-DD)."),
    end_date: Optional[str] = Query(None, description="Custom range end date (YYYY-MM-DD)."),
):
    """Lead-to-order conversion and revenue for Facebook leads."""
    resolved_range = resolve_date_range(period=period, start_date=start_date, end_date=end_date, default_period="all")
    return _build_facebook_lead_conversion_report(session, resolved_range)


@router.get("/facebook-lead-conversion.csv")
async def download_facebook_lead_conversion_report_csv(
    session: Session = Depends(get_session),
    current_user=Depends(get_current_user),
    period: Optional[str] = Query(None),
    start_date: Optional[str] = Query(None, description="Custom range start date (YYYY-MM-DD)."),
    end_date: Optional[str] = Query(None, description="Custom range end date (YYYY-MM-DD)."),
):
    """Download Facebook lead-to-order conversion report as CSV."""
    resolved_range = resolve_date_range(period=period, start_date=start_date, end_date=end_date, default_period="all")
    report = _build_facebook_lead_conversion_report(session, resolved_range)
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow([
        "Lead Date",
        "Accepted Date",
        "Lead Name",
        "Email",
        "Phone",
        "Postcode",
        "Lead Status",
        "Lead Source",
        "Advert Profile",
        "Product Interest",
        "Lead Type",
        "Product Type",
        "Quote Number",
        "Order Number",
        "Order Date",
        "Order Amount",
        "Days To Convert",
        "Converted",
        "Created In Period",
        "Converted In Period",
        "Order Count",
        "Won Without Order",
    ])
    for row in report.rows:
        writer.writerow([
            row.lead_created_at.isoformat(),
            row.accepted_at.isoformat() if row.accepted_at else "",
            row.lead_name,
            row.email or "",
            row.phone or "",
            row.postcode or "",
            row.lead_status,
            row.lead_source,
            row.advert_profile_name,
            row.product_interest or "",
            row.lead_type,
            row.product_type,
            row.quote_number or "",
            row.order_number or "",
            row.order_created_at.isoformat() if row.order_created_at else "",
            f"{row.order_amount:.2f}" if row.order_amount is not None else "",
            f"{row.days_to_convert:.1f}" if row.days_to_convert is not None else "",
            "Yes" if row.converted else "No",
            "Yes" if row.created_in_period else "No",
            "Yes" if row.converted_in_period else "No",
            row.order_count,
            "Yes" if row.won_without_order else "No",
        ])

    filename = f"Facebook_Lead_To_Order_Report_{datetime.utcnow().strftime('%Y-%m-%d')}.csv"
    return Response(
        content=output.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/facebook-lead-conversion/pdf")
async def download_facebook_lead_conversion_report_pdf(
    session: Session = Depends(get_session),
    current_user=Depends(get_current_user),
    period: Optional[str] = Query(None),
    start_date: Optional[str] = Query(None, description="Custom range start date (YYYY-MM-DD)."),
    end_date: Optional[str] = Query(None, description="Custom range end date (YYYY-MM-DD)."),
):
    """Download Facebook lead-to-order conversion report as PDF."""
    resolved_range = resolve_date_range(period=period, start_date=start_date, end_date=end_date, default_period="all")
    report = _build_facebook_lead_conversion_report(session, resolved_range)
    data = report.model_dump()
    company_settings = _get_company_settings(session)
    company_name = (company_settings.trading_name or company_settings.company_name or "LeadLock") if company_settings else "LeadLock"
    buffer = generate_facebook_lead_conversion_pdf(data, company_name, company_settings=company_settings)
    pdf_content = buffer.read()
    filename = f"Facebook_Lead_To_Order_Report_{datetime.utcnow().strftime('%Y-%m-%d')}.pdf"
    return Response(
        content=pdf_content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# --- Closer Performance Report ---

@router.get("/closer-performance", response_model=CloserPerformanceReport)
async def get_closer_performance_report(
    session: Session = Depends(get_session),
    current_user=Depends(get_current_user),
):
    """Wins and revenue by salesperson."""
    users = list(session.exec(select(User)).all())

    accepted_quotes = list(
        session.exec(
            select(Quote)
            .where(Quote.status == QuoteStatus.ACCEPTED)
            .where(quote_counts_toward_stats())
        ).all()
    )
    items_by_quote_id = _batch_quote_items_by_quote_id(
        session, [q.id for q in accepted_quotes if q.id is not None]
    )
    revenue_by_user: dict[int, Decimal] = defaultdict(lambda: Decimal("0"))
    for quote in accepted_quotes:
        owner_id = quote.owner_id if quote.owner_id is not None else quote.created_by_id
        if owner_id is None:
            continue
        revenue_by_user[int(owner_id)] += _quote_turnover_amount(
            quote, items_by_quote_id, session
        )

    closers = []
    for user in users:
        leads_assigned = session.exec(
            select(func.count(Lead.id)).where(
                Lead.assigned_to_id == user.id,
                lead_counts_toward_stats(),
            )
        ).one()

        won_count = session.exec(
            select(func.count(Lead.id)).where(
                Lead.assigned_to_id == user.id,
                Lead.status == LeadStatus.WON,
                lead_counts_toward_stats(),
            )
        ).one()

        total_revenue = revenue_by_user.get(int(user.id), Decimal("0")) if user.id is not None else Decimal("0")

        if leads_assigned > 0 or won_count > 0 or total_revenue > 0:
            closers.append(CloserPerformanceItem(
                user_id=user.id,
                full_name=user.full_name,
                leads_assigned=leads_assigned,
                won_count=won_count,
                total_revenue=total_revenue,
            ))

    closers.sort(key=lambda x: x.total_revenue, reverse=True)
    return CloserPerformanceReport(
        generated_at=datetime.utcnow(),
        closers=closers,
    )


@router.get("/closer-performance/pdf")
async def get_closer_performance_pdf(
    session: Session = Depends(get_session),
    current_user=Depends(get_current_user),
):
    """Download Closer Performance Report as PDF."""
    report = await get_closer_performance_report(session=session, current_user=current_user)
    data = {
        "closers": [c.model_dump() for c in report.closers],
    }
    for c in data["closers"]:
        c["total_revenue"] = float(c["total_revenue"])
    company_settings = _get_company_settings(session)
    company_name = (company_settings.trading_name or company_settings.company_name or "LeadLock") if company_settings else "LeadLock"
    buffer = generate_closer_performance_pdf(data, company_name, company_settings=company_settings)
    pdf_content = buffer.read()
    fn = f"Closer_Performance_Report_{datetime.utcnow().strftime('%Y-%m-%d')}.pdf"
    return Response(
        content=pdf_content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{fn}"'},
    )


# --- Quote Engagement Report ---

@router.get("/quote-engagement", response_model=QuoteEngagementReport)
async def get_quote_engagement_report(
    session: Session = Depends(get_session),
    current_user=Depends(get_current_user),
    period: Optional[str] = Query(None),
    start_date: Optional[str] = Query(None, description="Custom range start date (YYYY-MM-DD)."),
    end_date: Optional[str] = Query(None, description="Custom range end date (YYYY-MM-DD)."),
):
    """Sent vs viewed vs no reply."""
    resolved_range = resolve_date_range(period=period, start_date=start_date, end_date=end_date, default_period="all")
    quote_filter = Quote.status.in_([
        QuoteStatus.SENT, QuoteStatus.VIEWED, QuoteStatus.ACCEPTED,
        QuoteStatus.REJECTED, QuoteStatus.EXPIRED,
    ])
    if resolved_range.period != "all":
        quote_filter = quote_filter & (Quote.sent_at >= resolved_range.start) & (Quote.sent_at <= resolved_range.end)

    quote_stats_filter = quote_filter & quote_counts_toward_stats()

    sent_count = session.exec(select(func.count(Quote.id)).where(quote_stats_filter)).one()

    viewed_count = session.exec(
        select(func.count(Quote.id)).where(quote_stats_filter, Quote.viewed_at.isnot(None))
    ).one()

    not_opened_count = session.exec(
        select(func.count(Quote.id)).where(quote_stats_filter, Quote.viewed_at.is_(None))
    ).one()

    viewed_no_reply_count = session.exec(
        select(func.count(Quote.id)).where(
            quote_stats_filter,
            Quote.viewed_at.isnot(None),
            Quote.status.notin_([QuoteStatus.ACCEPTED, QuoteStatus.REJECTED]),
        )
    ).one()

    accepted_count = session.exec(
        select(func.count(Quote.id)).where(quote_stats_filter, Quote.status == QuoteStatus.ACCEPTED)
    ).one()

    rejected_count = session.exec(
        select(func.count(Quote.id)).where(quote_stats_filter, Quote.status == QuoteStatus.REJECTED)
    ).one()

    return QuoteEngagementReport(
        period=resolved_range.period,
        start_date=resolved_range.start,
        end_date=resolved_range.end,
        generated_at=datetime.utcnow(),
        sent_count=sent_count,
        viewed_count=viewed_count,
        not_opened_count=not_opened_count,
        viewed_no_reply_count=viewed_no_reply_count,
        accepted_count=accepted_count,
        rejected_count=rejected_count,
    )


@router.get("/quote-engagement/pdf")
async def get_quote_engagement_pdf(
    session: Session = Depends(get_session),
    current_user=Depends(get_current_user),
    period: Optional[str] = Query(None),
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
):
    """Download Quote Engagement Report as PDF."""
    report = await get_quote_engagement_report(
        session=session,
        current_user=current_user,
        period=period,
        start_date=start_date,
        end_date=end_date,
    )
    data = report.model_dump()
    company_settings = _get_company_settings(session)
    company_name = (company_settings.trading_name or company_settings.company_name or "LeadLock") if company_settings else "LeadLock"
    buffer = generate_quote_engagement_pdf(data, company_name, company_settings=company_settings)
    pdf_content = buffer.read()
    fn = f"Quote_Engagement_Report_{datetime.utcnow().strftime('%Y-%m-%d')}.pdf"
    return Response(
        content=pdf_content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{fn}"'},
    )


# --- Sales Report ---

def _as_naive_utc(value: Optional[datetime]) -> Optional[datetime]:
    """Normalize DB datetimes so range compares never mix aware/naive values."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    from datetime import timezone
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _in_range(value: Optional[datetime], start: datetime, end: datetime) -> bool:
    normalized = _as_naive_utc(value)
    if normalized is None:
        return False
    return start <= normalized <= end


def _quote_stats_filter():
    """Include unlinked quotes; exclude sandbox-customer quotes only."""
    return or_(
        Quote.customer_id.is_(None),
        quote_counts_toward_stats(),
    )


def _period_label(start: datetime, end: datetime) -> str:
    return f"{start.strftime('%d %b %Y')} – {end.strftime('%d %b %Y')}"


def _metric_block(amounts: list[Decimal]) -> SalesReportMetricBlock:
    count = len(amounts)
    total = sum(amounts, Decimal("0")) if amounts else Decimal("0")
    average = total / Decimal(count) if count else Decimal("0")
    return SalesReportMetricBlock(count=count, total_value=total, average_value=average)


def _sales_report_order_name(
    order: Order,
    *,
    customers_by_id: dict,
    quotes_by_id: dict,
    leads_by_id: dict,
) -> str:
    if order.customer_id:
        customer = customers_by_id.get(int(order.customer_id))
        if customer and customer.name:
            return customer.name
    quote = quotes_by_id.get(int(order.quote_id)) if order.quote_id else None
    if quote:
        if quote.dealer_customer_name:
            return quote.dealer_customer_name
        if quote.lead_id:
            lead = leads_by_id.get(int(quote.lead_id))
            if lead and lead.name:
                return lead.name
    return "Unknown"


def _sales_report_order_lead_type(
    order: Order,
    *,
    quotes_by_id: dict,
    leads_by_id: dict,
) -> Optional[str]:
    quote = quotes_by_id.get(int(order.quote_id)) if order.quote_id else None
    if not quote or not quote.lead_id:
        return None
    lead = leads_by_id.get(int(quote.lead_id))
    if not lead or lead.lead_type is None:
        return None
    return _enum_value(lead.lead_type, default="")


def _build_sales_report_order_rows(
    session: Session,
    accepted_orders: List[Order],
) -> List[SalesReportOrderRow]:
    if not accepted_orders:
        return []

    customer_ids = {int(o.customer_id) for o in accepted_orders if o.customer_id}
    quote_ids = {int(o.quote_id) for o in accepted_orders if o.quote_id}
    
    # For add-on orders, fetch parent orders to get their quote_ids
    parent_order_ids = {int(o.parent_order_id) for o in accepted_orders if o.parent_order_id}
    parent_orders_by_id = {}
    if parent_order_ids:
        parent_orders_by_id = {
            int(p.id): p
            for p in session.exec(select(Order).where(Order.id.in_(parent_order_ids))).all()
            if p.id is not None
        }
        # Add parent quote_ids to our lookup set
        for parent in parent_orders_by_id.values():
            if parent.quote_id:
                quote_ids.add(int(parent.quote_id))

    customers_by_id = {}
    if customer_ids:
        customers_by_id = {
            int(c.id): c
            for c in session.exec(select(Customer).where(Customer.id.in_(customer_ids))).all()
            if c.id is not None
        }

    quotes_by_id = {}
    if quote_ids:
        quotes_by_id = {
            int(q.id): q
            for q in session.exec(select(Quote).where(Quote.id.in_(quote_ids))).all()
            if q.id is not None
        }

    items_by_quote_id = _batch_quote_items_by_quote_id(session, quote_ids)

    lead_ids = {int(q.lead_id) for q in quotes_by_id.values() if q.lead_id}
    leads_by_id = {}
    if lead_ids:
        leads_by_id = {
            int(lead.id): lead
            for lead in session.exec(select(Lead).where(Lead.id.in_(lead_ids))).all()
            if lead.id is not None
        }

    ordered = sorted(
        accepted_orders,
        key=lambda o: (_as_naive_utc(o.created_at) or datetime.min, o.order_number or ""),
    )
    
    result_rows = []
    for order in ordered:
        # For add-ons, use parent's quote for salesperson credit
        effective_quote_id = order.quote_id
        if not effective_quote_id and order.parent_order_id:
            parent = parent_orders_by_id.get(int(order.parent_order_id))
            if parent:
                effective_quote_id = parent.quote_id
        
        quote = quotes_by_id.get(int(effective_quote_id)) if effective_quote_id else None
        
        result_rows.append(
            SalesReportOrderRow(
                customer_name=_sales_report_order_name(
                    order,
                    customers_by_id=customers_by_id,
                    quotes_by_id=quotes_by_id,
                    leads_by_id=leads_by_id,
                ),
                lead_type=_sales_report_order_lead_type(
                    order,
                    quotes_by_id=quotes_by_id,
                    leads_by_id=leads_by_id,
                ),
                order_number=order.order_number,
                total_amount=_order_turnover_amount(
                    order,
                    quote,
                    items_by_quote_id,
                    session,
                ),
            )
        )
    
    return result_rows


def _build_sales_report_metrics(
    session: Session,
    resolved_range: ResolvedDateRange,
) -> Tuple[SalesReportPeriodMetrics, List[SalesReportOrderRow]]:
    """Compute Sales Report metrics and accepted-order rows for one date window."""
    apply_range = resolved_range.period != "all"
    start, end = resolved_range.start, resolved_range.end

    lead_date_filter = None
    if apply_range:
        lead_date_filter = (Lead.created_at >= start) & (Lead.created_at <= end)

    def _lead_count(extra=None):
        stmt = select(func.count(Lead.id)).where(lead_counts_toward_stats())
        if lead_date_filter is not None:
            stmt = stmt.where(lead_date_filter)
        if extra is not None:
            stmt = stmt.where(extra)
        return scalar_int(session.exec(stmt).one())

    leads_count = _lead_count()
    qualified_count = _lead_count(
        Lead.status.in_([LeadStatus.QUALIFIED, LeadStatus.QUOTED, LeadStatus.WON])
    )

    created_stmt = select(Quote).where(_quote_stats_filter())
    sent_stmt = (
        select(Quote)
        .where(_quote_stats_filter())
        .where(Quote.status != QuoteStatus.DRAFT)
        .where(Quote.sent_at.isnot(None))
    )
    lost_stmt = (
        select(Quote)
        .where(_quote_stats_filter())
        .where(Quote.status == QuoteStatus.REJECTED)
        .where(Quote.loss_category.isnot(None))
    )
    closed_stmt = (
        select(Quote)
        .where(_quote_stats_filter())
        .where(Quote.status == QuoteStatus.REJECTED)
        .where(Quote.loss_category.is_(None))
    )
    accepted_stmt = (
        select(Order)
        .join(Quote, Quote.id == Order.quote_id)
        .where(_quote_stats_filter())
    )

    if apply_range:
        created_stmt = created_stmt.where(Quote.created_at >= start).where(Quote.created_at <= end)
        sent_stmt = sent_stmt.where(Quote.sent_at >= start).where(Quote.sent_at <= end)
        lost_stmt = lost_stmt.where(Quote.updated_at >= start).where(Quote.updated_at <= end)
        closed_stmt = closed_stmt.where(Quote.updated_at >= start).where(Quote.updated_at <= end)
        accepted_stmt = accepted_stmt.where(Order.created_at >= start).where(Order.created_at <= end)

    created_quotes = list(session.exec(created_stmt).all())
    sent_quotes = list(session.exec(sent_stmt).all())
    lost_quotes = list(session.exec(lost_stmt).all())
    closed_quotes = list(session.exec(closed_stmt).all())
    accepted_orders = list(session.exec(accepted_stmt).all())

    if apply_range:
        created_quotes = [q for q in created_quotes if _in_range(q.created_at, start, end)]
        sent_quotes = [q for q in sent_quotes if _in_range(q.sent_at, start, end)]
        lost_quotes = [q for q in lost_quotes if _in_range(q.updated_at, start, end)]
        closed_quotes = [q for q in closed_quotes if _in_range(q.updated_at, start, end)]
        accepted_orders = [o for o in accepted_orders if _in_range(o.created_at, start, end)]

    all_metric_quotes = created_quotes + sent_quotes + lost_quotes + closed_quotes
    quote_ids_for_items = {int(q.id) for q in all_metric_quotes if q.id is not None}
    quote_ids_for_items.update(int(o.quote_id) for o in accepted_orders if o.quote_id)
    items_by_quote_id = _batch_quote_items_by_quote_id(session, quote_ids_for_items)

    quotes_by_id_for_orders = {}
    order_quote_ids = {int(o.quote_id) for o in accepted_orders if o.quote_id}
    if order_quote_ids:
        quotes_by_id_for_orders = {
            int(q.id): q
            for q in session.exec(select(Quote).where(Quote.id.in_(order_quote_ids))).all()
            if q.id is not None
        }

    def _quote_amounts(quotes: list[Quote]) -> list[Decimal]:
        return [
            _quote_turnover_amount(q, items_by_quote_id, session)
            for q in quotes
        ]

    rejected_amounts = _quote_amounts(lost_quotes + closed_quotes)
    accepted_amounts = [
        _order_turnover_amount(
            o,
            quotes_by_id_for_orders.get(int(o.quote_id)) if o.quote_id else None,
            items_by_quote_id,
            session,
        )
        for o in accepted_orders
    ]

    metrics = SalesReportPeriodMetrics(
        label=_period_label(start, end),
        start_date=start,
        end_date=end,
        leads_count=leads_count,
        qualified_count=qualified_count,
        quotes_created=_metric_block(_quote_amounts(created_quotes)),
        quotes_sent=_metric_block(_quote_amounts(sent_quotes)),
        quotes_accepted=_metric_block(accepted_amounts),
        quotes_rejected=_metric_block(rejected_amounts),
        quotes_lost=_metric_block(_quote_amounts(lost_quotes)),
        quotes_closed=_metric_block(_quote_amounts(closed_quotes)),
    )
    return metrics, _build_sales_report_order_rows(session, accepted_orders)


def _sales_report_metric_floats(block: SalesReportMetricBlock) -> dict:
    return {
        "count": block.count,
        "total_value": float(block.total_value),
        "average_value": float(block.average_value),
    }


def _sales_report_pdf_payload(report: SalesReport) -> dict:
    data = report.model_dump()
    data["start_date"] = report.start_date.isoformat()
    data["end_date"] = report.end_date.isoformat()
    for key in (
        "quotes_created",
        "quotes_sent",
        "quotes_accepted",
        "quotes_rejected",
        "quotes_lost",
        "quotes_closed",
    ):
        data[key] = _sales_report_metric_floats(getattr(report, key))
    data["orders"] = [
        {
            "customer_name": row.customer_name,
            "lead_type": row.lead_type,
            "order_number": row.order_number,
            "total_amount": float(row.total_amount),
        }
        for row in report.orders
    ]
    if report.comparison:
        cmp = data["comparison"]
        cmp["start_date"] = report.comparison.start_date.isoformat()
        cmp["end_date"] = report.comparison.end_date.isoformat()
        for key in (
            "quotes_created",
            "quotes_sent",
            "quotes_accepted",
            "quotes_rejected",
            "quotes_lost",
            "quotes_closed",
        ):
            cmp[key] = _sales_report_metric_floats(getattr(report.comparison, key))
    return data


@router.get("/sales-report", response_model=SalesReport)
async def get_sales_report(
    session: Session = Depends(get_session),
    current_user=Depends(get_current_user),
    period: Optional[str] = Query(None, description="Period: all, week, month, quarter, year."),
    start_date: Optional[str] = Query(None, description="Custom range start date (YYYY-MM-DD)."),
    end_date: Optional[str] = Query(None, description="Custom range end date (YYYY-MM-DD)."),
    compare: bool = Query(True, description="Include equal-length prior period comparison."),
):
    """Weekly meeting Sales Report for the selected date range."""
    resolved_range = resolve_date_range(
        period=period, start_date=start_date, end_date=end_date, default_period="week"
    )
    current, orders = _build_sales_report_metrics(session, resolved_range)

    comparison: Optional[SalesReportPeriodMetrics] = None
    if compare:
        prior = previous_equal_range(resolved_range)
        if prior is not None:
            comparison, _ = _build_sales_report_metrics(session, prior)

    period_label = (
        f"{resolved_range.start.strftime('%d %b')} - {resolved_range.end.strftime('%d %b %Y')}"
    )

    return SalesReport(
        period=resolved_range.period,
        period_label=period_label,
        generated_at=datetime.utcnow(),
        start_date=resolved_range.start,
        end_date=resolved_range.end,
        leads_count=current.leads_count,
        qualified_count=current.qualified_count,
        quotes_created=current.quotes_created,
        quotes_sent=current.quotes_sent,
        quotes_accepted=current.quotes_accepted,
        quotes_rejected=current.quotes_rejected,
        quotes_lost=current.quotes_lost,
        quotes_closed=current.quotes_closed,
        orders=orders,
        comparison=comparison,
    )


@router.get("/sales-report/pdf")
async def get_sales_report_pdf(
    session: Session = Depends(get_session),
    current_user=Depends(get_current_user),
    period: Optional[str] = Query(None),
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    compare: bool = Query(True),
):
    """Download Sales Report as PDF."""
    report = await get_sales_report(
        session=session,
        current_user=current_user,
        period=period,
        start_date=start_date,
        end_date=end_date,
        compare=compare,
    )
    data = _sales_report_pdf_payload(report)
    company_settings = _get_company_settings(session)
    company_name = (
        (company_settings.trading_name or company_settings.company_name or "LeadLock")
        if company_settings
        else "LeadLock"
    )
    buffer = generate_sales_report_pdf(data, company_name, company_settings=company_settings)
    pdf_content = buffer.read()
    if report.period == "custom":
        fn = (
            f"Sales_Report_{report.start_date.strftime('%Y-%m-%d')}"
            f"_to_{report.end_date.strftime('%Y-%m-%d')}.pdf"
        )
    else:
        fn = f"Sales_Report_{report.period}_{report.end_date.strftime('%Y-%m-%d')}.pdf"
    return Response(
        content=pdf_content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{fn}"'},
    )


# --- Discount Usage Report (offered vs taken) ---


def _discount_report_customer_name(
    quote: Quote,
    *,
    customers_by_id: dict,
    leads_by_id: dict,
) -> str:
    if quote.customer_id:
        customer = customers_by_id.get(int(quote.customer_id))
        if customer and customer.name:
            return customer.name
    if quote.dealer_customer_name:
        return quote.dealer_customer_name
    if quote.lead_id:
        lead = leads_by_id.get(int(quote.lead_id))
        if lead and lead.name:
            return lead.name
    return "Unknown"


def _joined_discount_names(lines: List[QuoteDiscount]) -> str:
    names: List[str] = []
    seen: set[str] = set()
    for line in sorted(lines, key=lambda d: ((d.description or "").casefold(), d.id or 0)):
        name = (line.description or "").strip() or "Discount"
        if name not in seen:
            seen.add(name)
            names.append(name)
    return "; ".join(names) if names else "Discount"


def _aggregate_quote_discount_row(
    *,
    quote: Quote,
    lines: List[QuoteDiscount],
    customer_name: str,
    order: Optional[Order],
    order_value: Decimal,
    event_date: datetime,
) -> DiscountUsageRow:
    """Collapse one or more QuoteDiscount lines into a single quote-level report row."""
    discount_ids = [int(d.id) for d in lines if d.id is not None]
    return DiscountUsageRow(
        quote_discount_id=min(discount_ids) if discount_ids else 0,
        quote_id=int(quote.id),
        customer_name=customer_name,
        quote_number=quote.quote_number,
        order_number=order.order_number if order else None,
        order_id=int(order.id) if order and order.id is not None else None,
        order_value=order_value,
        discount_name=_joined_discount_names(lines),
        discount_amount=sum((_decimal_or_zero(d.discount_amount) for d in lines), Decimal("0")),
        event_date=event_date,
    )


def _build_discount_usage_report(
    session: Session,
    resolved_range: ResolvedDateRange,
) -> DiscountUsageReport:
    """Build offered (applied_at) vs taken (accepted) discount rows for the range."""
    discounts = list(
        session.exec(
            select(QuoteDiscount)
            .join(Quote, QuoteDiscount.quote_id == Quote.id)
            .where(_quote_stats_filter())
        ).all()
    )
    if not discounts:
        return DiscountUsageReport(
            period=resolved_range.period,
            period_label=_period_label(resolved_range.start, resolved_range.end),
            generated_at=datetime.utcnow(),
            start_date=resolved_range.start,
            end_date=resolved_range.end,
            summary=DiscountUsageSummary(),
            offered=[],
            taken=[],
        )

    quote_ids = {int(d.quote_id) for d in discounts}
    quotes_by_id = {
        int(q.id): q
        for q in session.exec(select(Quote).where(Quote.id.in_(quote_ids))).all()
        if q.id is not None
    }

    customer_ids = {int(q.customer_id) for q in quotes_by_id.values() if q.customer_id}
    customers_by_id = {}
    if customer_ids:
        customers_by_id = {
            int(c.id): c
            for c in session.exec(select(Customer).where(Customer.id.in_(customer_ids))).all()
            if c.id is not None
        }

    lead_ids = {int(q.lead_id) for q in quotes_by_id.values() if q.lead_id}
    leads_by_id = {}
    if lead_ids:
        leads_by_id = {
            int(lead.id): lead
            for lead in session.exec(select(Lead).where(Lead.id.in_(lead_ids))).all()
            if lead.id is not None
        }

    orders = list(
        session.exec(select(Order).where(Order.quote_id.in_(quote_ids))).all()
    )
    orders_by_quote_id = {int(o.quote_id): o for o in orders if o.quote_id is not None}

    # Group by quote so product-scope / multi-line discounts become one quote-level row.
    discounts_by_quote: dict[int, List[QuoteDiscount]] = defaultdict(list)
    for discount in discounts:
        if discount.id is None:
            continue
        discounts_by_quote[int(discount.quote_id)].append(discount)

    offered: List[DiscountUsageRow] = []
    taken: List[DiscountUsageRow] = []

    for quote_id, quote_discounts in discounts_by_quote.items():
        quote = quotes_by_id.get(quote_id)
        if quote is None:
            continue

        customer_name = _discount_report_customer_name(
            quote,
            customers_by_id=customers_by_id,
            leads_by_id=leads_by_id,
        )
        order = orders_by_quote_id.get(quote_id)

        offered_lines = [
            d
            for d in quote_discounts
            if _in_range(d.applied_at, resolved_range.start, resolved_range.end)
        ]
        if offered_lines:
            offered.append(
                _aggregate_quote_discount_row(
                    quote=quote,
                    lines=offered_lines,
                    customer_name=customer_name,
                    order=order,
                    order_value=_decimal_or_zero(quote.subtotal),
                    event_date=min(
                        (_as_naive_utc(d.applied_at) or d.applied_at) for d in offered_lines
                    ),
                )
            )

        if order is not None:
            taken_at = _order_accepted_at(order, quote)
            if _in_range(taken_at, resolved_range.start, resolved_range.end):
                taken.append(
                    _aggregate_quote_discount_row(
                        quote=quote,
                        lines=quote_discounts,
                        customer_name=customer_name,
                        order=order,
                        order_value=_decimal_or_zero(order.subtotal),
                        event_date=_as_naive_utc(taken_at) or taken_at,
                    )
                )

    offered.sort(key=lambda row: (row.event_date, row.quote_number, row.discount_name))
    taken.sort(key=lambda row: (row.event_date, row.order_number or "", row.discount_name))

    offered_total = sum((row.discount_amount for row in offered), Decimal("0"))
    taken_total = sum((row.discount_amount for row in taken), Decimal("0"))

    return DiscountUsageReport(
        period=resolved_range.period,
        period_label=_period_label(resolved_range.start, resolved_range.end),
        generated_at=datetime.utcnow(),
        start_date=resolved_range.start,
        end_date=resolved_range.end,
        summary=DiscountUsageSummary(
            offered_count=len(offered),
            offered_total=offered_total,
            offered_quote_count=len({row.quote_id for row in offered}),
            taken_count=len(taken),
            taken_total=taken_total,
            taken_order_count=len({row.order_id for row in taken if row.order_id is not None}),
        ),
        offered=offered,
        taken=taken,
    )


def _discount_usage_pdf_payload(report: DiscountUsageReport) -> dict:
    return {
        "period": report.period,
        "period_label": report.period_label,
        "start_date": report.start_date,
        "end_date": report.end_date,
        "generated_at": report.generated_at,
        "summary": {
            "offered_count": report.summary.offered_count,
            "offered_total": float(report.summary.offered_total),
            "offered_quote_count": report.summary.offered_quote_count,
            "taken_count": report.summary.taken_count,
            "taken_total": float(report.summary.taken_total),
            "taken_order_count": report.summary.taken_order_count,
        },
        "offered": [
            {
                "customer_name": row.customer_name,
                "quote_number": row.quote_number,
                "order_number": row.order_number,
                "order_value": float(row.order_value),
                "discount_name": row.discount_name,
                "discount_amount": float(row.discount_amount),
                "event_date": row.event_date,
            }
            for row in report.offered
        ],
        "taken": [
            {
                "customer_name": row.customer_name,
                "quote_number": row.quote_number,
                "order_number": row.order_number,
                "order_value": float(row.order_value),
                "discount_name": row.discount_name,
                "discount_amount": float(row.discount_amount),
                "event_date": row.event_date,
            }
            for row in report.taken
        ],
    }


@router.get("/discount-usage", response_model=DiscountUsageReport)
async def get_discount_usage_report(
    session: Session = Depends(get_session),
    current_user=Depends(get_current_user),
    period: Optional[str] = Query(None, description="Period: all, week, month, quarter, year."),
    start_date: Optional[str] = Query(None, description="Custom range start date (YYYY-MM-DD)."),
    end_date: Optional[str] = Query(None, description="Custom range end date (YYYY-MM-DD)."),
):
    """Discounts offered on quotes vs taken on accepted orders for the selected range."""
    resolved_range = resolve_date_range(
        period=period, start_date=start_date, end_date=end_date, default_period="week"
    )
    return _build_discount_usage_report(session, resolved_range)


@router.get("/discount-usage.csv")
async def download_discount_usage_report_csv(
    session: Session = Depends(get_session),
    current_user=Depends(get_current_user),
    period: Optional[str] = Query(None),
    start_date: Optional[str] = Query(None, description="Custom range start date (YYYY-MM-DD)."),
    end_date: Optional[str] = Query(None, description="Custom range end date (YYYY-MM-DD)."),
):
    """Download discount offered vs taken report as CSV."""
    resolved_range = resolve_date_range(
        period=period, start_date=start_date, end_date=end_date, default_period="week"
    )
    report = _build_discount_usage_report(session, resolved_range)
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow([
        "Status",
        "Date",
        "Customer Name",
        "Quote Number",
        "Order Number",
        "Order Value",
        "Discount Name",
        "Discount Amount",
    ])
    for row in report.offered:
        writer.writerow([
            "Offered",
            row.event_date.isoformat(),
            row.customer_name,
            row.quote_number,
            row.order_number or "",
            f"{row.order_value:.2f}",
            row.discount_name,
            f"{row.discount_amount:.2f}",
        ])
    for row in report.taken:
        writer.writerow([
            "Taken",
            row.event_date.isoformat(),
            row.customer_name,
            row.quote_number,
            row.order_number or "",
            f"{row.order_value:.2f}",
            row.discount_name,
            f"{row.discount_amount:.2f}",
        ])

    if report.period == "custom":
        filename = (
            f"Discount_Usage_Report_{report.start_date.strftime('%Y-%m-%d')}"
            f"_to_{report.end_date.strftime('%Y-%m-%d')}.csv"
        )
    else:
        filename = f"Discount_Usage_Report_{report.period}_{report.end_date.strftime('%Y-%m-%d')}.csv"
    return Response(
        content=output.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/discount-usage/pdf")
async def download_discount_usage_report_pdf(
    session: Session = Depends(get_session),
    current_user=Depends(get_current_user),
    period: Optional[str] = Query(None),
    start_date: Optional[str] = Query(None, description="Custom range start date (YYYY-MM-DD)."),
    end_date: Optional[str] = Query(None, description="Custom range end date (YYYY-MM-DD)."),
):
    """Download discount offered vs taken report as PDF."""
    report = await get_discount_usage_report(
        session=session,
        current_user=current_user,
        period=period,
        start_date=start_date,
        end_date=end_date,
    )
    data = _discount_usage_pdf_payload(report)
    company_settings = _get_company_settings(session)
    company_name = (
        (company_settings.trading_name or company_settings.company_name or "LeadLock")
        if company_settings
        else "LeadLock"
    )
    buffer = generate_discount_usage_pdf(data, company_name, company_settings=company_settings)
    pdf_content = buffer.read()
    if report.period == "custom":
        fn = (
            f"Discount_Usage_Report_{report.start_date.strftime('%Y-%m-%d')}"
            f"_to_{report.end_date.strftime('%Y-%m-%d')}.pdf"
        )
    else:
        fn = f"Discount_Usage_Report_{report.period}_{report.end_date.strftime('%Y-%m-%d')}.pdf"
    return Response(
        content=pdf_content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{fn}"'},
    )
