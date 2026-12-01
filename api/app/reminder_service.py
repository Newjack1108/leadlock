"""
Service for detecting stale leads and quotes and generating reminders.
"""
from sqlmodel import Session, select, func, and_, or_
from datetime import datetime, timedelta, date
from typing import List, Optional, Set, Tuple
from app.models import (
    Lead, Quote, QuoteEmail, Activity, Reminder, ReminderRule, ReminderType,
    ReminderPriority, SuggestedAction, LeadStatus, QuoteStatus, OpportunityStage,
    AutomatedReminderCleanupSuppression, ReminderCleanupTargetKind,
)
from app.constants import QUOTE_LIST_EXCLUDED_STATUSES
from app.stale_reference_service import (
    resolve_stale_reference_for_lead,
    resolve_stale_reference_for_quote,
    resolve_stale_reference_for_opportunity,
)
from app.stats_exclusion import is_stats_excluded_customer_id
from app.lead_delete import PRE_QUALIFY_SPAM_STATUSES


def get_reminder_cleanup_target(
    *, reminder_type: ReminderType, lead_id: Optional[int], quote_id: Optional[int]
) -> Optional[Tuple[ReminderCleanupTargetKind, int]]:
    if quote_id is not None:
        return (ReminderCleanupTargetKind.QUOTE, quote_id)
    if lead_id is not None:
        return (ReminderCleanupTargetKind.LEAD, lead_id)
    return None


def _load_cleanup_suppression_keys(
    session: Session,
    *,
    target_kind: ReminderCleanupTargetKind,
    target_ids: Set[int],
    reminder_types: Set[ReminderType],
) -> Set[Tuple[int, ReminderType]]:
    if not target_ids or not reminder_types:
        return set()
    rows = session.exec(
        select(AutomatedReminderCleanupSuppression).where(
            AutomatedReminderCleanupSuppression.target_kind == target_kind,
            AutomatedReminderCleanupSuppression.target_id.in_(target_ids),
            AutomatedReminderCleanupSuppression.reminder_type.in_(tuple(reminder_types)),
        )
    ).all()
    return {
        (row.target_id, row.reminder_type)
        for row in rows
    }


def quote_excluded_from_stale_reminders(quote: Quote) -> bool:
    """Won/accepted quotes should not trigger stale follow-up or customer outreach."""
    if quote.status == QuoteStatus.ACCEPTED:
        return True
    if quote.accepted_at is not None:
        return True
    if quote.awaiting_planning_permission:
        return True
    return False


def latest_quotes_per_customer(quotes: List[Quote]) -> List[Quote]:
    """
    Keep only the latest quote per customer.
    Ordering: sent_at (non-null first), then created_at, then id.
    Quotes without a customer_id are kept as-is.
    """
    latest_by_customer: dict[int, Quote] = {}
    no_customer_quotes: List[Quote] = []

    def _ordering_key(quote: Quote) -> tuple:
        sent_at = quote.sent_at or datetime.min
        created_at = quote.created_at or datetime.min
        # Prefer sent quotes over unsent, then most recent timestamps, then id for stability.
        return (quote.sent_at is not None, sent_at, created_at, quote.id or 0)

    for quote in quotes:
        if quote.customer_id is None:
            no_customer_quotes.append(quote)
            continue

        current = latest_by_customer.get(quote.customer_id)
        if current is None or _ordering_key(quote) > _ordering_key(current):
            latest_by_customer[quote.customer_id] = quote

    return list(latest_by_customer.values()) + no_customer_quotes


def dismiss_open_reminders_for_quote(session: Session, quote_id: int) -> int:
    """Set dismissed_at on open (not dismissed, not acted) reminders tied to this quote."""
    now = datetime.utcnow()
    statement = select(Reminder).where(
        and_(
            Reminder.quote_id == quote_id,
            Reminder.dismissed_at.is_(None),
            Reminder.acted_upon_at.is_(None),
        )
    )
    rows = list(session.exec(statement).all())
    for reminder in rows:
        reminder.dismissed_at = now
        session.add(reminder)
    return len(rows)


def get_last_activity_date(customer_id: Optional[int], session: Session) -> Optional[datetime]:
    """Get the most recent activity date for a customer."""
    if not customer_id:
        return None
    
    statement = select(func.max(Activity.created_at)).where(Activity.customer_id == customer_id)
    result = session.exec(statement).first()
    return result


def calculate_days_stale(last_date: Optional[datetime], reference_date: Optional[datetime] = None) -> int:
    """Calculate days since last_date. If reference_date is provided, use that instead of now."""
    if not last_date:
        return 999  # Very stale if no date
    
    if reference_date:
        delta = reference_date - last_date
    else:
        delta = datetime.utcnow() - last_date
    
    return max(0, delta.days)


def calculate_minutes_stale(last_date: Optional[datetime], reference_date: Optional[datetime] = None) -> int:
    """Calculate whole minutes since last_date. If reference_date is provided, use that instead of now."""
    if not last_date:
        return 999 * 24 * 60  # Parity with calculate_days_stale sentinel (999 days), in minutes

    if reference_date:
        delta = reference_date - last_date
    else:
        delta = datetime.utcnow() - last_date

    return max(0, int(delta.total_seconds() // 60))


def get_suggested_action_for_lead(lead: Lead, days_stale: int) -> SuggestedAction:
    """Determine suggested action based on lead status and days stale."""
    if lead.status == LeadStatus.QUOTED:
        if days_stale > 10:
            return SuggestedAction.MARK_LOST
        return SuggestedAction.FOLLOW_UP
    elif lead.status in [LeadStatus.QUALIFIED, LeadStatus.ENGAGED]:
        if days_stale > 14:
            return SuggestedAction.MARK_LOST
        return SuggestedAction.CONTACT_CUSTOMER
    elif days_stale > 14:
        return SuggestedAction.MARK_LOST
    return SuggestedAction.FOLLOW_UP


def get_suggested_action_for_quote(quote: Quote, days_stale: int) -> SuggestedAction:
    """Determine suggested action based on quote status and days stale."""
    if quote.status == QuoteStatus.EXPIRED:
        return SuggestedAction.REVIEW_QUOTE
    elif quote.status == QuoteStatus.SENT:
        if days_stale > 14:
            return SuggestedAction.REVIEW_QUOTE
        return SuggestedAction.RESEND_QUOTE
    return SuggestedAction.REVIEW_QUOTE


def calculate_priority(days_stale: int, base_priority: ReminderPriority) -> ReminderPriority:
    """Calculate priority based on days stale and base priority."""
    if days_stale >= 14:
        return ReminderPriority.URGENT
    elif days_stale >= 10:
        if base_priority == ReminderPriority.LOW:
            return ReminderPriority.MEDIUM
        elif base_priority == ReminderPriority.MEDIUM:
            return ReminderPriority.HIGH
        return ReminderPriority.URGENT
    elif days_stale >= 7:
        if base_priority == ReminderPriority.LOW:
            return ReminderPriority.MEDIUM
        return base_priority
    return base_priority


def detect_stale_leads(session: Session) -> List[Tuple[Lead, ReminderRule, int]]:
    """
    Detect stale leads based on active reminder rules.
    Returns list of (lead, rule, days_stale) tuples.
    """
    stale_items = []
    now = datetime.utcnow()
    
    # Get active rules for leads
    statement = select(ReminderRule).where(
        and_(
            ReminderRule.entity_type == "LEAD",
            ReminderRule.is_active == True
        )
    )
    rules = session.exec(statement).all()
    
    for rule in rules:
        # Get leads matching this rule's status
        lead_statement = select(Lead).where(Lead.status == rule.status)
        if rule.status:
            try:
                lead_status = LeadStatus(rule.status)
                # Pre-qualify leads should not generate stale reminders for sales.
                if lead_status in PRE_QUALIFY_SPAM_STATUSES:
                    continue
                lead_statement = select(Lead).where(Lead.status == lead_status)
            except ValueError:
                continue
        
        leads = session.exec(lead_statement).all()
        
        for lead in leads:
            if lead.status in PRE_QUALIFY_SPAM_STATUSES:
                continue
            if is_stats_excluded_customer_id(session, lead.customer_id):
                continue

            days_stale = 0
            minutes_stale = 0

            if rule.check_type == "LAST_ACTIVITY":
                # Check time since last activity
                last_activity = get_last_activity_date(lead.customer_id, session)
                if not last_activity:
                    # No activity at all, use created_at or updated_at
                    last_activity = lead.updated_at or lead.created_at
                days_stale = calculate_days_stale(last_activity)
                minutes_stale = calculate_minutes_stale(last_activity)
            elif rule.check_type == "STATUS_DURATION":
                # Check time since status change (updated_at)
                days_stale = calculate_days_stale(lead.updated_at)
                minutes_stale = calculate_minutes_stale(lead.updated_at)

            # Check if stale based on threshold (whole minutes)
            if minutes_stale >= rule.threshold_minutes:
                stale_items.append((lead, rule, days_stale))
    
    return stale_items


def detect_stale_quotes(session: Session) -> List[Tuple[Quote, ReminderRule, int]]:
    """
    Detect stale quotes based on active reminder rules.
    Returns list of (quote, rule, days_stale) tuples.
    """
    stale_items = []
    now = datetime.utcnow()
    
    # Get active rules for quotes
    statement = select(ReminderRule).where(
        and_(
            ReminderRule.entity_type == "QUOTE",
            ReminderRule.is_active == True
        )
    )
    rules = session.exec(statement).all()
    
    for rule in rules:
        # Get quotes matching this rule's status
        quote_statement = select(Quote)
        if rule.status:
            try:
                quote_status = QuoteStatus(rule.status)
                quote_statement = select(Quote).where(Quote.status == quote_status)
            except ValueError:
                continue
        else:
            # No status filter - check all quotes (non-accepted only)
            quote_statement = select(Quote).where(
                Quote.status != QuoteStatus.ACCEPTED,
                Quote.accepted_at.is_(None),
            )
        
        quotes = session.exec(quote_statement).all()
        quotes = latest_quotes_per_customer(quotes)
        
        for quote in quotes:
            if quote_excluded_from_stale_reminders(quote):
                continue
            if is_stats_excluded_customer_id(session, quote.customer_id):
                continue
            days_stale = 0
            
            minutes_stale = 0
            if rule.check_type == "SENT_DATE":
                # Check time since quote was sent
                if not quote.sent_at:
                    continue  # Skip quotes that haven't been sent
                days_stale = calculate_days_stale(quote.sent_at)
                minutes_stale = calculate_minutes_stale(quote.sent_at)
            elif rule.check_type == "VALID_UNTIL":
                # Check if quote is expired
                if not quote.valid_until:
                    continue
                if quote.valid_until < now:
                    days_stale = calculate_days_stale(quote.valid_until)
                    minutes_stale = calculate_minutes_stale(quote.valid_until)
                else:
                    continue  # Not expired yet
            elif rule.check_type == "STATUS_DURATION":
                # Check time since status change (updated_at)
                days_stale = calculate_days_stale(quote.updated_at)
                minutes_stale = calculate_minutes_stale(quote.updated_at)
            elif rule.check_type == "SENT_NOT_OPENED":
                # Quote sent but view link never opened (nudge after 48h)
                if not quote.sent_at:
                    continue
                # Any QuoteEmail for this quote with opened_at set?
                open_stmt = select(QuoteEmail).where(
                    and_(QuoteEmail.quote_id == quote.id, QuoteEmail.opened_at.isnot(None))
                )
                if session.exec(open_stmt).first() is not None:
                    continue  # Already opened
                days_stale = calculate_days_stale(quote.sent_at)
                minutes_stale = calculate_minutes_stale(quote.sent_at)
            elif rule.check_type == "OPENED_NO_REPLY":
                # Quote was opened but no reply (phone call reminder after X days)
                if quote.status != QuoteStatus.SENT:
                    continue
                if quote.viewed_at is None:
                    continue  # Not opened
                days_stale = calculate_days_stale(quote.viewed_at)
                minutes_stale = calculate_minutes_stale(quote.viewed_at)
            else:
                continue  # Unknown check_type, skip

            # Check if stale based on threshold (whole minutes)
            if minutes_stale >= rule.threshold_minutes:
                stale_items.append((quote, rule, days_stale))
    
    return stale_items


def detect_stale_opportunities(session: Session) -> List[Tuple[Quote, str, int]]:
    """
    Detect opportunities that need attention based on opportunity-specific rules.
    Returns list of (quote, reason, days_overdue) tuples.
    """
    stale_items = []
    now = datetime.utcnow()
    
    # Get all open opportunities (not WON/LOST)
    statement = select(Quote).where(
        and_(
            Quote.opportunity_stage.isnot(None),
            Quote.opportunity_stage.notin_([OpportunityStage.WON, OpportunityStage.LOST]),
            Quote.status.notin_(QUOTE_LIST_EXCLUDED_STATUSES),
            Quote.status != QuoteStatus.ACCEPTED,
            Quote.accepted_at.is_(None),
        )
    )
    opportunities = session.exec(statement).all()
    
    for opp in opportunities:
        if is_stats_excluded_customer_id(session, opp.customer_id):
            continue

        # Check 1: Overdue next action
        if opp.next_action_due_date and opp.next_action_due_date < now:
            days_overdue = calculate_days_stale(opp.next_action_due_date)
            stale_items.append((opp, "OVERDUE_NEXT_ACTION", days_overdue))
        
        # Check 2: Expected close date passed
        if opp.expected_close_date and opp.expected_close_date < now:
            days_overdue = calculate_days_stale(opp.expected_close_date)
            stale_items.append((opp, "CLOSE_DATE_PASSED", days_overdue))
        
        # Check 3: Quote sent and no reply (QUOTE_SENT stage)
        if opp.opportunity_stage == OpportunityStage.QUOTE_SENT and opp.sent_at:
            days_since_sent = calculate_days_stale(opp.sent_at)
            if days_since_sent >= 2 and days_since_sent < 5:
                stale_items.append((opp, "QUOTE_SENT_SOFT_NUDGE", days_since_sent))
            elif days_since_sent >= 5 and days_since_sent < 10:
                stale_items.append((opp, "QUOTE_SENT_FIRM_FOLLOWUP", days_since_sent))
            elif days_since_sent >= 10:
                stale_items.append((opp, "QUOTE_SENT_ESCALATION", days_since_sent))
        
        # Check 4: No activity in X days (configurable, default 7 days)
        if opp.customer_id:
            last_activity = get_last_activity_date(opp.customer_id, session)
            if last_activity:
                days_since_activity = calculate_days_stale(last_activity)
                if days_since_activity >= 7:  # Configurable threshold
                    stale_items.append((opp, "NO_ACTIVITY", days_since_activity))
            else:
                # No activity at all
                days_since_created = calculate_days_stale(opp.created_at)
                if days_since_created >= 7:
                    stale_items.append((opp, "NO_ACTIVITY", days_since_created))
    
    return stale_items


def get_suggested_action_for_opportunity(quote: Quote, reason: str, days_overdue: int) -> SuggestedAction:
    """Determine suggested action based on opportunity issue."""
    if reason == "OVERDUE_NEXT_ACTION":
        return SuggestedAction.FOLLOW_UP
    elif reason == "CLOSE_DATE_PASSED":
        return SuggestedAction.REVIEW_QUOTE
    elif reason in ["QUOTE_SENT_SOFT_NUDGE", "QUOTE_SENT_FIRM_FOLLOWUP"]:
        return SuggestedAction.RESEND_QUOTE
    elif reason == "QUOTE_SENT_ESCALATION":
        return SuggestedAction.MARK_LOST
    elif reason == "NO_ACTIVITY":
        if days_overdue >= 14:
            return SuggestedAction.MARK_LOST
        return SuggestedAction.CONTACT_CUSTOMER
    return SuggestedAction.FOLLOW_UP


def generate_reminders(session: Session, user_id: Optional[int] = None) -> int:
    """
    Generate reminder records for stale leads and quotes.
    Returns count of reminders created.
    """
    count = 0
    now = datetime.utcnow()
    
    # Detect stale leads
    stale_leads = detect_stale_leads(session)
    stale_quotes = detect_stale_quotes(session)
    stale_opportunities = detect_stale_opportunities(session)

    lead_cleanup_suppressions = _load_cleanup_suppression_keys(
        session,
        target_kind=ReminderCleanupTargetKind.LEAD,
        target_ids={lead.id for lead, _, _ in stale_leads if lead.id is not None},
        reminder_types={ReminderType.LEAD_STALE},
    )
    quote_cleanup_suppressions = _load_cleanup_suppression_keys(
        session,
        target_kind=ReminderCleanupTargetKind.QUOTE,
        target_ids={
            quote.id
            for quote, _, _ in stale_quotes
            if quote.id is not None
        } | {
            opp.id
            for opp, _, _ in stale_opportunities
            if opp.id is not None
        },
        reminder_types={
            ReminderType.QUOTE_STALE,
            ReminderType.QUOTE_EXPIRING,
            ReminderType.QUOTE_EXPIRED,
            ReminderType.QUOTE_NOT_OPENED,
            ReminderType.QUOTE_OPENED_NO_REPLY,
        },
    )
    
    for lead, rule, days_stale in stale_leads:
        if lead.id is not None and (lead.id, ReminderType.LEAD_STALE) in lead_cleanup_suppressions:
            continue
        # Check if reminder already exists for this lead and rule
        existing = session.exec(
            select(Reminder).where(
                and_(
                    Reminder.lead_id == lead.id,
                    Reminder.reminder_type == ReminderType.LEAD_STALE,
                )
            )
        ).first()
        
        if existing:
            if existing.acted_upon_at or existing.dismissed_at:
                continue  # Don't create or update; reminder was completed or dismissed
            # Update existing reminder if days_stale increased
            if days_stale > existing.days_stale:
                ref_at, ref_label = resolve_stale_reference_for_lead(lead, rule, session)
                existing.days_stale = days_stale
                existing.priority = calculate_priority(days_stale, rule.priority)
                existing.message = f"Lead has been stale for {days_stale} days"
                existing.stale_reference_at = ref_at
                existing.stale_source_label = ref_label
                session.add(existing)
            continue
        
        # Determine assigned user (lead's assigned user or fallback)
        assigned_to_id = lead.assigned_to_id or user_id
        if not assigned_to_id:
            continue  # Skip if no assigned user
        
        # Get suggested action
        suggested_action = get_suggested_action_for_lead(lead, days_stale)
        
        # Calculate priority
        priority = calculate_priority(days_stale, rule.priority)
        ref_at, ref_label = resolve_stale_reference_for_lead(lead, rule, session)
        
        # Create reminder
        reminder = Reminder(
            reminder_type=ReminderType.LEAD_STALE,
            lead_id=lead.id,
            customer_id=lead.customer_id,
            assigned_to_id=assigned_to_id,
            priority=priority,
            title=f"Stale Lead: {lead.name}",
            message=f"Lead '{lead.name}' has been stale for {days_stale} days (Status: {lead.status.value})",
            suggested_action=suggested_action,
            days_stale=days_stale,
            stale_reference_at=ref_at,
            stale_source_label=ref_label,
        )
        session.add(reminder)
        count += 1
    
    for quote, rule, days_stale in stale_quotes:
        # Determine reminder type
        if rule.check_type == "VALID_UNTIL" and quote.valid_until and quote.valid_until < now:
            reminder_type = ReminderType.QUOTE_EXPIRED
        elif rule.check_type == "SENT_NOT_OPENED":
            reminder_type = ReminderType.QUOTE_NOT_OPENED
        elif rule.check_type == "OPENED_NO_REPLY":
            reminder_type = ReminderType.QUOTE_OPENED_NO_REPLY
        elif days_stale >= 7:
            reminder_type = ReminderType.QUOTE_STALE
        else:
            reminder_type = ReminderType.QUOTE_EXPIRING

        if quote.id is not None and (quote.id, reminder_type) in quote_cleanup_suppressions:
            continue

        # Check if reminder already exists for this quote, type, and rule (by message pattern or rule)
        existing = session.exec(
            select(Reminder).where(
                and_(
                    Reminder.quote_id == quote.id,
                    Reminder.reminder_type == reminder_type,
                )
            )
        ).first()

        if existing:
            if existing.acted_upon_at or existing.dismissed_at:
                continue  # Don't create or update; reminder was completed or dismissed
            # Update existing reminder if days_stale increased
            if days_stale > existing.days_stale:
                ref_at, ref_label = resolve_stale_reference_for_quote(quote, rule)
                existing.days_stale = days_stale
                existing.priority = calculate_priority(days_stale, rule.priority)
                if reminder_type == ReminderType.QUOTE_EXPIRED:
                    existing.message = f"Quote {quote.quote_number} has expired"
                elif rule.check_type == "SENT_NOT_OPENED":
                    existing.message = f"Quote {quote.quote_number} not opened in 48h. Send a nudge."
                elif rule.check_type == "OPENED_NO_REPLY":
                    existing.message = f"Quote {quote.quote_number} opened but no reply for {days_stale} days. Schedule a call."
                else:
                    existing.message = f"Quote {quote.quote_number} has been stale for {days_stale} days"
                existing.stale_reference_at = ref_at
                existing.stale_source_label = ref_label
                session.add(existing)
            continue

        # Get customer for assigned user
        if not quote.customer_id:
            continue

        # Get quote creator as assigned user
        assigned_to_id = quote.created_by_id or user_id
        if not assigned_to_id:
            continue

        # Use rule's suggested_action for open-tracking rules (RESEND_QUOTE / PHONE_CALL)
        if rule.check_type in ("SENT_NOT_OPENED", "OPENED_NO_REPLY"):
            suggested_action = rule.suggested_action
        else:
            suggested_action = get_suggested_action_for_quote(quote, days_stale)

        # Calculate priority
        priority = calculate_priority(days_stale, rule.priority)

        # Title and message
        if reminder_type == ReminderType.QUOTE_EXPIRED:
            title = f"Expired Quote: {quote.quote_number}"
            message = f"Quote {quote.quote_number} expired on {quote.valid_until.strftime('%Y-%m-%d') if quote.valid_until else 'N/A'}"
        elif rule.check_type == "SENT_NOT_OPENED":
            title = f"Quote not opened: {quote.quote_number}"
            message = f"Quote {quote.quote_number} not opened in 48h. Send a nudge."
        elif rule.check_type == "OPENED_NO_REPLY":
            title = f"Quote opened, no reply: {quote.quote_number}"
            message = f"Quote {quote.quote_number} was opened but no reply for {days_stale} days. Schedule a call."
        else:
            title = f"Stale Quote: {quote.quote_number}"
            message = f"Quote {quote.quote_number} has been stale for {days_stale} days (Status: {quote.status.value})"

        ref_at, ref_label = resolve_stale_reference_for_quote(quote, rule)
        reminder = Reminder(
            reminder_type=reminder_type,
            quote_id=quote.id,
            customer_id=quote.customer_id,
            assigned_to_id=assigned_to_id,
            priority=priority,
            title=title,
            message=message,
            suggested_action=suggested_action,
            days_stale=days_stale,
            stale_reference_at=ref_at,
            stale_source_label=ref_label,
        )
        session.add(reminder)
        count += 1
    
    for opp, reason, days_overdue in stale_opportunities:
        # Determine reminder type and priority
        if reason == "OVERDUE_NEXT_ACTION":
            reminder_type = ReminderType.QUOTE_STALE  # Reuse existing type
            priority = ReminderPriority.URGENT if days_overdue >= 3 else ReminderPriority.HIGH
            title = f"Overdue Next Action: {opp.quote_number}"
            message = f"Next action '{opp.next_action}' was due {days_overdue} days ago"
        elif reason == "CLOSE_DATE_PASSED":
            reminder_type = ReminderType.QUOTE_EXPIRED  # Reuse existing type
            priority = ReminderPriority.URGENT
            title = f"Close Date Passed: {opp.quote_number}"
            message = f"Expected close date passed {days_overdue} days ago. Status update required."
        elif reason == "QUOTE_SENT_SOFT_NUDGE":
            reminder_type = ReminderType.QUOTE_STALE
            priority = ReminderPriority.MEDIUM
            title = f"Quote Follow-Up: {opp.quote_number}"
            message = f"Quote sent {days_overdue} days ago. Consider following up."
        elif reason == "QUOTE_SENT_FIRM_FOLLOWUP":
            reminder_type = ReminderType.QUOTE_STALE
            priority = ReminderPriority.HIGH
            title = f"Quote Follow-Up Required: {opp.quote_number}"
            message = f"Quote sent {days_overdue} days ago. Firm follow-up needed."
        elif reason == "QUOTE_SENT_ESCALATION":
            reminder_type = ReminderType.QUOTE_STALE
            priority = ReminderPriority.URGENT
            title = f"Deal Stalling: {opp.quote_number}"
            message = f"Quote sent {days_overdue} days ago. Deal may be stalling - consider marking as lost."
        elif reason == "NO_ACTIVITY":
            reminder_type = ReminderType.QUOTE_STALE
            priority = ReminderPriority.HIGH if days_overdue >= 14 else ReminderPriority.MEDIUM
            title = f"No Activity: {opp.quote_number}"
            message = f"No activity logged for {days_overdue} days. Follow up required."
        else:
            continue

        if opp.id is not None and (opp.id, reminder_type) in quote_cleanup_suppressions:
            continue
        
        # Check if reminder already exists
        existing = session.exec(
            select(Reminder).where(
                and_(
                    Reminder.quote_id == opp.id,
                    Reminder.reminder_type == reminder_type,
                    Reminder.dismissed_at.is_(None)
                )
            )
        ).first()
        
        if existing:
            # Update existing reminder
            if days_overdue > existing.days_stale:
                ref_at, ref_label = resolve_stale_reference_for_opportunity(opp, reason, session)
                existing.days_stale = days_overdue
                existing.priority = priority
                existing.message = message
                existing.stale_reference_at = ref_at
                existing.stale_source_label = ref_label
                session.add(existing)
            continue
        
        # Get assigned user (opportunity owner or creator)
        assigned_to_id = opp.owner_id or opp.created_by_id or user_id
        if not assigned_to_id:
            continue
        
        # Get suggested action
        suggested_action = get_suggested_action_for_opportunity(opp, reason, days_overdue)
        
        ref_at, ref_label = resolve_stale_reference_for_opportunity(opp, reason, session)
        # Create reminder
        reminder = Reminder(
            reminder_type=reminder_type,
            quote_id=opp.id,
            customer_id=opp.customer_id,
            assigned_to_id=assigned_to_id,
            priority=priority,
            title=title,
            message=message,
            suggested_action=suggested_action,
            days_stale=days_overdue,
            stale_reference_at=ref_at,
            stale_source_label=ref_label,
        )
        session.add(reminder)
        count += 1
    
    from app.review_request_service import generate_review_reminders

    count += generate_review_reminders(session)

    # Generate planning decision reminders for quotes with expected decision dates
    count += generate_planning_decision_reminders(session, user_id)

    session.commit()
    return count


def generate_planning_decision_reminders(session: Session, user_id: Optional[int] = None) -> int:
    """
    Generate reminders for quotes with expected planning decision dates on or after today.
    Quote stays flagged (awaiting_planning_permission stays True), but staff get a check-in reminder.
    """
    count = 0
    today = date.today()
    
    # Find quotes awaiting planning with expected decision date on or after today
    statement = select(Quote).where(
        and_(
            Quote.awaiting_planning_permission == True,
            Quote.awaiting_planning_permission_expected_decision_date.isnot(None),
            Quote.awaiting_planning_permission_expected_decision_date <= today,
        )
    )
    quotes = session.exec(statement).all()
    
    for quote in quotes:
        if quote.id is None or quote.awaiting_planning_permission_expected_decision_date is None:
            continue
            
        # Only exclude accepted/won quotes (not awaiting planning, since that's what we're checking)
        if quote.status == QuoteStatus.ACCEPTED or quote.accepted_at is not None:
            continue
            
        if is_stats_excluded_customer_id(session, quote.customer_id):
            continue
        
        # Check if reminder already exists for this quote and type
        existing = session.exec(
            select(Reminder).where(
                and_(
                    Reminder.quote_id == quote.id,
                    Reminder.reminder_type == ReminderType.MANUAL,
                    Reminder.title.like(f"%Planning decision due%{quote.quote_number}%"),
                    Reminder.dismissed_at.is_(None),
                    Reminder.acted_upon_at.is_(None),
                )
            )
        ).first()
        
        if existing:
            continue
        
        # Get assigned user (quote creator or fallback)
        assigned_to_id = quote.created_by_id or user_id
        if not assigned_to_id:
            continue
        
        # Calculate days since expected decision date
        days_since = (today - quote.awaiting_planning_permission_expected_decision_date).days
        
        if days_since == 0:
            message = f"Planning decision expected today for quote {quote.quote_number}. Check with customer."
        elif days_since > 0:
            message = f"Planning decision was expected {days_since} day{'s' if days_since != 1 else ''} ago for quote {quote.quote_number}. Follow up with customer."
        else:
            # Future date - shouldn't happen with our WHERE clause, but be defensive
            continue
        
        reminder = Reminder(
            reminder_type=ReminderType.MANUAL,
            quote_id=quote.id,
            customer_id=quote.customer_id,
            assigned_to_id=assigned_to_id,
            priority=ReminderPriority.MEDIUM,
            title=f"Planning decision due - {quote.quote_number}",
            message=message,
            suggested_action=SuggestedAction.CONTACT_CUSTOMER,
            days_stale=days_since if days_since > 0 else 0,
            due_date=quote.awaiting_planning_permission_expected_decision_date,
        )
        session.add(reminder)
        count += 1
    
    return count
