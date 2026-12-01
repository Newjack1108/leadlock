from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator
from typing import Optional, List
from datetime import datetime, date
from decimal import Decimal
from enum import Enum
from app.models import (
    Customer,
    LeadStatus, ActivityType, Timeframe, UserRole, ProductCategory,
    ConfiguratorFrontFace,
    ConfiguratorConnectionProfile,
    QuoteStatus, QuoteTemperature, DiscountType, DiscountScope, DiscountRequestStatus,
    LeadType, LeadSource, EmailDirection, ReminderPriority, ReminderType,
    SuggestedAction, OpportunityStage, LossCategory, InstallationLeadTime,
    SmsDirection, ScheduledSmsStatus, ScheduledEmailStatus, MessengerDirection, QuoteItemLineType, QuoteFulfillmentMethod,
    SmsBotMode, DealerDiscountMode,
    CustomerFileKind, WeeklyPlanItemStatus, WeeklyPlanScope,
)

MIN_PASSWORD_LENGTH = 12


def _validate_password_strength(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    if not isinstance(v, str) or len(v) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters")
    return v


class Token(BaseModel):
    access_token: str
    token_type: str


class LoginQuoteResponse(BaseModel):
    quote: str
    source: str


class UserLogin(BaseModel):
    """Login body. Use plain str for email (not EmailStr) so stored addresses always validate."""

    email: str
    password: str

    @field_validator("email")
    @classmethod
    def normalize_email(cls, v: str) -> str:
        normalized = (v or "").strip()
        if not normalized:
            raise ValueError("Email is required")
        return normalized

    @field_validator("password")
    @classmethod
    def password_present(cls, v: str) -> str:
        if v is None or not isinstance(v, str):
            raise ValueError("Password is required")
        return v


class BootstrapCreate(BaseModel):
    """Create first director when no users exist. No auth required."""
    email: EmailStr
    full_name: str
    password: str

    @field_validator("password")
    @classmethod
    def password_strong(cls, v: str) -> str:
        return _validate_password_strength(v)  # type: ignore[return-value]


class UserResponse(BaseModel):
    id: int
    email: str
    full_name: str
    role: UserRole
    can_access_configurator: bool = False
    on_leave: bool = False
    leave_until: Optional[date] = None


class UserCreate(BaseModel):
    email: EmailStr
    full_name: str
    password: str
    role: UserRole
    dealer_id: Optional[int] = None
    dealer_commission_pct: Optional[int] = None

    @field_validator("password")
    @classmethod
    def password_strong(cls, v: str) -> str:
        return _validate_password_strength(v)  # type: ignore[return-value]


class UserUpdate(BaseModel):
    full_name: Optional[str] = None
    role: Optional[UserRole] = None
    password: Optional[str] = None
    dealer_id: Optional[int] = None
    dealer_commission_pct: Optional[int] = None
    on_leave: Optional[bool] = None
    leave_until: Optional[date] = None

    @field_validator("password")
    @classmethod
    def password_strong(cls, v: Optional[str]) -> Optional[str]:
        return _validate_password_strength(v)


class SystemAttributionBackfillRequest(BaseModel):
    user_id: Optional[int] = None
    email: Optional[EmailStr] = None
    dry_run: bool = True

    @model_validator(mode="after")
    def validate_source_selector(self):
        if bool(self.user_id) == bool(self.email):
            raise ValueError("Provide exactly one of user_id or email")
        return self


class SystemAttributionBackfillResponse(BaseModel):
    source_user_id: int
    source_email: str
    source_full_name: str
    system_user_id: int
    dry_run: bool
    activities_updated: int
    emails_updated: int
    sms_messages_updated: int
    status_history_updated: int
    total_updated: int


class UserListResponse(BaseModel):
    id: int
    email: str
    full_name: str
    role: UserRole
    dealer_id: Optional[int] = None
    dealer_commission_pct: Optional[int] = None
    is_active: bool
    on_leave: bool = False
    leave_until: Optional[date] = None
    created_at: datetime


class AssignableUserResponse(BaseModel):
    """Minimal user info for task assignee pickers (any authenticated user)."""
    id: int
    full_name: str
    email: str


class ConfiguratorAccessResponse(BaseModel):
    enabled: bool
    mode: str


class ConfiguratorBoxPlacement(BaseModel):
    id: str
    product_id: int
    x: Decimal = Decimal("0")
    y: Decimal = Decimal("0")
    rotation: int = 0

    @field_validator("rotation")
    @classmethod
    def rotation_must_be_face_aligned(cls, value: int) -> int:
        if value not in (0, 90, 180, 270):
            raise ValueError("rotation must be one of 0, 90, 180, 270")
        return value


class ConfiguratorExtraSelection(BaseModel):
    product_id: int
    quantity: Optional[Decimal] = None


class ConfiguratorDeliveryEstimateInclusion(str, Enum):
    NONE = "none"
    DELIVERY_ONLY = "delivery_only"
    DELIVERY_AND_INSTALL = "delivery_and_install"
    COLLECTION = "collection"


class QuoteConfigurationPayload(BaseModel):
    schema_version: int = 1
    name: Optional[str] = None
    boxes: List[ConfiguratorBoxPlacement] = Field(default_factory=list)
    extras: List[ConfiguratorExtraSelection] = Field(default_factory=list)
    delivery_estimate_inclusion: ConfiguratorDeliveryEstimateInclusion = (
        ConfiguratorDeliveryEstimateInclusion.NONE
    )


class ConfiguratorPreviewRequest(BaseModel):
    configuration: QuoteConfigurationPayload
    customer_postcode: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def accept_legacy_configuration_payload(cls, data):
        if isinstance(data, dict) and "configuration" not in data and "boxes" in data:
            return {"configuration": data}
        return data


class ConfiguratorValidationIssue(BaseModel):
    code: str
    severity: str
    message: str
    box_ids: List[str] = Field(default_factory=list)


class ConfiguratorGeneratedLine(BaseModel):
    product_id: Optional[int] = None
    description: str
    quantity: Decimal
    unit_price: Decimal
    is_custom: bool = False
    sort_order: int = 0
    parent_index: Optional[int] = None
    include_in_building_discount: bool = True
    line_type: Optional[QuoteItemLineType] = None


class ConfiguratorPreviewResponse(BaseModel):
    valid: bool
    issues: List[ConfiguratorValidationIssue] = Field(default_factory=list)
    items: List[ConfiguratorGeneratedLine] = Field(default_factory=list)
    subtotal: Decimal = Decimal("0")
    total_boxes: int = 0


class ConfiguratorCatalogResponse(BaseModel):
    items: List["ProductResponse"] = Field(default_factory=list)
    extras: List["ProductResponse"] = Field(default_factory=list)


class PublicConfiguratorProductResponse(BaseModel):
    """Limited product fields for unauthenticated configurator catalog."""

    id: int
    name: str
    description: Optional[str] = None
    category: ProductCategory
    is_extra: bool
    base_price: Decimal
    unit: str
    image_url: Optional[str] = None
    size: Optional[str] = None
    height: Optional[str] = None
    width: Optional[Decimal] = None
    length: Optional[Decimal] = None
    configurator_width: Optional[Decimal] = None
    configurator_length: Optional[Decimal] = None
    configurator_front_face: Optional[ConfiguratorFrontFace] = None
    configurator_connection_profile: Optional[ConfiguratorConnectionProfile] = None
    configurator_is_corner_box: bool = False
    configurator_is_starter_box: bool = False
    allow_in_configurator: bool = False
    configurator_per_box: bool = False

    class Config:
        from_attributes = True
        json_encoders = {Decimal: str}


class PublicConfiguratorCatalogResponse(BaseModel):
    items: List[PublicConfiguratorProductResponse] = Field(default_factory=list)
    extras: List[PublicConfiguratorProductResponse] = Field(default_factory=list)


class QuoteConfigurationResponse(BaseModel):
    quote_id: int
    version: int
    configuration: QuoteConfigurationPayload
    created_by_id: int
    created_at: datetime
    updated_at: datetime


class PublicConfiguratorStartRequest(BaseModel):
    campaign_slug: Optional[str] = "configure"


class PublicConfiguratorStartResponse(BaseModel):
    access_token: str
    configure_url: str
    status: str


class PublicConfiguratorRegisterRequest(BaseModel):
    name: str
    email: Optional[str] = None
    phone: Optional[str] = None
    postcode: Optional[str] = None

    @model_validator(mode="after")
    def require_contact(self):
        if not (self.email or "").strip() and not (self.phone or "").strip():
            raise ValueError("Email or phone is required")
        if not (self.name or "").strip():
            raise ValueError("Name is required")
        return self


class PublicConfiguratorContextResponse(BaseModel):
    status: str
    customer_name: Optional[str] = None
    quote_id: Optional[int] = None
    lead_id: Optional[int] = None
    submitted_at: Optional[datetime] = None
    configuration: Optional[QuoteConfigurationPayload] = None
    customer_postcode: Optional[str] = None


class ConfiguratorInviteCreateRequest(BaseModel):
    customer_id: Optional[int] = None
    lead_id: Optional[int] = None
    campaign_slug: Optional[str] = None


class ConfiguratorInviteResponse(BaseModel):
    id: int
    access_token: str
    configure_url: str
    status: str
    quote_id: Optional[int] = None
    lead_id: Optional[int] = None
    customer_id: Optional[int] = None
    customer_name: Optional[str] = None
    created_by_id: Optional[int] = None
    assigned_to_id: Optional[int] = None
    campaign_slug: Optional[str] = None
    submitted_at: Optional[datetime] = None
    staff_viewed_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    created_at: datetime


class ConfiguratorInviteUnreadCountResponse(BaseModel):
    count: int


class ConfiguratorInviteListResponse(BaseModel):
    items: List[ConfiguratorInviteResponse] = Field(default_factory=list)
    total: int


class UserEmailSettingsUpdate(BaseModel):
    smtp_host: Optional[str] = None
    smtp_port: Optional[int] = None
    smtp_user: Optional[str] = None
    smtp_password: Optional[str] = None
    smtp_use_tls: Optional[bool] = None
    smtp_from_email: Optional[str] = None
    smtp_from_name: Optional[str] = None
    imap_host: Optional[str] = None
    imap_port: Optional[int] = None
    imap_user: Optional[str] = None
    imap_password: Optional[str] = None
    imap_use_ssl: Optional[bool] = None
    email_signature: Optional[str] = None
    email_test_mode: Optional[bool] = None


class UserEmailSettingsResponse(BaseModel):
    smtp_host: Optional[str] = None
    smtp_port: Optional[int] = None
    smtp_user: Optional[str] = None
    smtp_use_tls: bool = True
    smtp_from_email: Optional[str] = None
    smtp_from_name: Optional[str] = None
    imap_host: Optional[str] = None
    imap_port: Optional[int] = None
    imap_user: Optional[str] = None
    imap_use_ssl: bool = True
    email_signature: Optional[str] = None
    email_test_mode: bool = False
    # Note: Passwords are excluded from response for security


class CustomerCreate(BaseModel):
    name: str
    email: Optional[str] = None
    phone: Optional[str] = None
    alternative_phone: Optional[str] = None
    address_line1: Optional[str] = None
    address_line2: Optional[str] = None
    city: Optional[str] = None
    county: Optional[str] = None
    postcode: Optional[str] = None
    country: Optional[str] = "United Kingdom"
    what3words: Optional[str] = None


class CustomerUpdate(BaseModel):
    name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    alternative_phone: Optional[str] = None
    address_line1: Optional[str] = None
    address_line2: Optional[str] = None
    city: Optional[str] = None
    county: Optional[str] = None
    postcode: Optional[str] = None
    country: Optional[str] = None
    what3words: Optional[str] = None
    automated_reminder_outreach_opt_out: Optional[bool] = None
    wrong_email_address: Optional[bool] = None
    # Only "Ninox" or null/empty allowed via PATCH (TEST protected in router)
    source_system: Optional[str] = None


class CustomerResponse(BaseModel):
    id: int
    customer_number: str
    name: str
    email: Optional[str]
    phone: Optional[str]
    alternative_phone: Optional[str] = None
    address_line1: Optional[str]
    address_line2: Optional[str]
    city: Optional[str]
    county: Optional[str]
    postcode: Optional[str]
    country: Optional[str]
    what3words: Optional[str] = None
    customer_since: datetime
    sms_bot_paused_until: Optional[datetime] = None
    sms_bot_stopped: bool = False
    automated_reminder_outreach_opt_out: bool = False
    wrong_email_address: bool = False
    exclude_from_stats: bool = False
    created_at: datetime
    updated_at: datetime
    messenger_psid: Optional[str] = None
    messenger_page_id: Optional[str] = None
    tracking_pixel_token: Optional[str] = None
    source_system: Optional[str] = None


def customer_to_response(customer: Customer) -> CustomerResponse:
    return CustomerResponse(
        id=customer.id,
        customer_number=customer.customer_number,
        name=customer.name,
        email=customer.email,
        phone=customer.phone,
        alternative_phone=getattr(customer, "alternative_phone", None),
        address_line1=customer.address_line1,
        address_line2=customer.address_line2,
        city=customer.city,
        county=customer.county,
        postcode=customer.postcode,
        country=customer.country,
        what3words=getattr(customer, "what3words", None),
        customer_since=customer.customer_since,
        sms_bot_paused_until=customer.sms_bot_paused_until,
        sms_bot_stopped=bool(getattr(customer, "sms_bot_stopped", False)),
        automated_reminder_outreach_opt_out=bool(
            getattr(customer, "automated_reminder_outreach_opt_out", False)
        ),
        wrong_email_address=bool(getattr(customer, "wrong_email_address", False)),
        exclude_from_stats=bool(getattr(customer, "exclude_from_stats", False)),
        created_at=customer.created_at,
        updated_at=customer.updated_at,
        messenger_psid=customer.messenger_psid,
        messenger_page_id=getattr(customer, "messenger_page_id", None),
        tracking_pixel_token=getattr(customer, "tracking_pixel_token", None),
        source_system=customer.source_system,
    )


class CustomerListResponse(BaseModel):
    items: List[CustomerResponse]
    total: int
    page: int
    page_size: int


class WebsiteVisitResponse(BaseModel):
    site: str
    visited_at: datetime


class WebsiteVisitsListResponse(BaseModel):
    visits: List[WebsiteVisitResponse]


class EmailCreate(BaseModel):
    customer_id: int
    to_email: str
    cc: Optional[str] = None
    bcc: Optional[str] = None
    subject: str
    body_html: Optional[str] = None
    body_text: Optional[str] = None
    template_id: Optional[int] = None  # EmailTemplate ID, None to use provided subject/body


class EmailComposePreviewRequest(BaseModel):
    customer_id: int
    body_html: Optional[str] = None
    body_text: Optional[str] = None
    subject: Optional[str] = None
    to_email: Optional[str] = None
    cc: Optional[str] = None
    attachment_filenames: List[str] = Field(default_factory=list)


class EmailComposePreviewResponse(BaseModel):
    subject: Optional[str] = None
    body_html: str
    to_email: Optional[str] = None
    cc: Optional[str] = None


class EmailResponse(BaseModel):
    id: int
    customer_id: int
    message_id: Optional[str]
    in_reply_to: Optional[str]
    thread_id: Optional[str]
    direction: EmailDirection
    from_email: str
    to_email: str
    cc: Optional[str]
    bcc: Optional[str]
    subject: str
    body_html: Optional[str]
    body_text: Optional[str]
    attachments: Optional[str]
    sent_at: Optional[datetime]
    received_at: Optional[datetime]
    read_at: Optional[datetime] = None
    created_by_id: Optional[int]
    created_at: datetime
    created_by_name: Optional[str] = None


class EmailReplyRequest(BaseModel):
    body_html: Optional[str] = None
    body_text: Optional[str] = None
    cc: Optional[str] = None
    bcc: Optional[str] = None


class SmsCreate(BaseModel):
    customer_id: int
    to_phone: Optional[str] = None
    body: str
    lead_id: Optional[int] = None


class SmsSenderKind(str, Enum):
    CUSTOMER = "customer"
    SMS_BOT = "sms_bot"
    SYSTEM = "system"
    USER = "user"


class SmsResponse(BaseModel):
    id: int
    customer_id: int
    lead_id: Optional[int] = None
    direction: SmsDirection
    from_phone: str
    to_phone: str
    body: str
    twilio_sid: Optional[str] = None
    sent_at: Optional[datetime] = None
    received_at: Optional[datetime] = None
    read_at: Optional[datetime] = None
    created_by_id: Optional[int] = None
    created_at: datetime
    created_by_name: Optional[str] = None
    sender_kind: SmsSenderKind


class SmsScheduledCreate(BaseModel):
    customer_id: int
    to_phone: str
    body: str
    scheduled_at: datetime


class SmsScheduledResponse(BaseModel):
    id: int
    customer_id: int
    to_phone: str
    body: str
    scheduled_at: datetime
    status: ScheduledSmsStatus
    created_by_id: int
    created_at: datetime
    sent_at: Optional[datetime] = None
    twilio_sid: Optional[str] = None
    failure_reason: Optional[str] = None


class SmsScheduledUpdate(BaseModel):
    scheduled_at: Optional[datetime] = None
    status: Optional[ScheduledSmsStatus] = None


class EmailScheduledCreate(BaseModel):
    customer_id: int
    to_email: str
    cc: Optional[str] = None
    bcc: Optional[str] = None
    subject: str
    body_html: Optional[str] = None
    body_text: Optional[str] = None
    scheduled_at: datetime


class EmailScheduledResponse(BaseModel):
    id: int
    customer_id: int
    to_email: str
    cc: Optional[str] = None
    bcc: Optional[str] = None
    subject: str
    body_html: Optional[str] = None
    body_text: Optional[str] = None
    attachments: Optional[str] = None
    scheduled_at: datetime
    status: ScheduledEmailStatus
    created_by_id: int
    created_at: datetime
    sent_at: Optional[datetime] = None
    message_id: Optional[str] = None
    failure_reason: Optional[str] = None


class EmailScheduledUpdate(BaseModel):
    scheduled_at: Optional[datetime] = None
    status: Optional[ScheduledEmailStatus] = None


class MessagesMarkReadResult(BaseModel):
    """IDs of received messages marked read in this request (read_at was null)."""
    marked_count: int
    marked_ids: List[int]


class MessageIdsMarkUnread(BaseModel):
    message_ids: List[int]


class MessagesMarkUnreadResult(BaseModel):
    unmarked_count: int


class SmsTemplateCreate(BaseModel):
    name: str
    description: Optional[str] = None
    body_template: str
    is_default: Optional[bool] = False


class SmsTemplateUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    body_template: Optional[str] = None
    is_default: Optional[bool] = None


class SmsTemplateResponse(BaseModel):
    id: int
    name: str
    description: Optional[str] = None
    body_template: str
    is_default: bool
    created_by_id: int
    created_at: datetime
    updated_at: datetime
    created_by_name: Optional[str] = None


class SmsTemplatePreviewRequest(BaseModel):
    customer_id: Optional[int] = None


class SmsTemplatePreviewResponse(BaseModel):
    body: str


class SalesDocumentResponse(BaseModel):
    id: int
    name: str
    filename: str
    content_type: Optional[str] = None
    file_size: Optional[int] = None
    category: Optional[str] = None
    created_at: Optional[str] = None


class EmailTemplateCreate(BaseModel):
    name: str
    description: Optional[str] = None
    subject_template: str
    body_template: str
    is_default: Optional[bool] = False


class EmailTemplateUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    subject_template: Optional[str] = None
    body_template: Optional[str] = None
    is_default: Optional[bool] = None


class EmailTemplateResponse(BaseModel):
    id: int
    name: str
    description: Optional[str]
    subject_template: str
    body_template: str
    is_default: bool
    created_by_id: int
    created_at: datetime
    updated_at: datetime
    created_by_name: Optional[str] = None


class EmailTemplatePreviewRequest(BaseModel):
    customer_id: Optional[int] = None  # If provided, use real customer data, otherwise use sample


class EmailTemplatePreviewResponse(BaseModel):
    subject: str
    body_html: str


class QuoteTemplateAttachedDocument(BaseModel):
    id: int
    name: str
    filename: str
    sort_order: int


class QuoteTemplateCreate(BaseModel):
    name: str
    description: Optional[str] = None
    email_subject_template: str
    email_body_template: str
    is_default: Optional[bool] = False
    sales_document_ids: Optional[List[int]] = None


class QuoteTemplateUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    email_subject_template: Optional[str] = None
    email_body_template: Optional[str] = None
    is_default: Optional[bool] = None
    sales_document_ids: Optional[List[int]] = None


class QuoteTemplateResponse(BaseModel):
    id: int
    name: str
    description: Optional[str]
    email_subject_template: str
    email_body_template: str
    is_default: bool
    created_by_id: int
    created_at: datetime
    created_by_name: Optional[str] = None
    attached_documents: List[QuoteTemplateAttachedDocument] = []


class QuoteTemplatePreviewRequest(BaseModel):
    quote_id: Optional[int] = None  # If provided, use real quote/customer; otherwise use sample


class QuoteTemplatePreviewResponse(BaseModel):
    subject: str
    body_html: str


class QuoteEmailSendRequest(BaseModel):
    template_id: int  # Required QuoteTemplate id (must exist)
    to_email: str
    cc: Optional[str] = None
    bcc: Optional[str] = None
    custom_message: Optional[str] = None  # Optional message appended to template
    include_available_extras: Optional[bool] = False  # Show optional extras section in view/PDF
    include_specification_sheet: Optional[bool] = False  # Include standard spec sheet in view/PDF


class QuoteEmailSendResponse(BaseModel):
    email_id: int
    quote_email_id: int
    message: str
    view_url: Optional[str] = None  # For testing: open/copy link when in test mode
    test_mode: Optional[bool] = None  # True when email was not sent via SMTP


class QuoteViewLinkResponse(BaseModel):
    view_url: Optional[str] = None  # Latest customer view link for this quote, or null


class QuoteShareLinkRequest(BaseModel):
    include_available_extras: Optional[bool] = False
    include_specification_sheet: Optional[bool] = False


class QuoteShareLinkResponse(BaseModel):
    view_url: str
    quote_email_id: int


class QuoteSendSmsRequest(BaseModel):
    to_phone: Optional[str] = None  # Defaults to customer phone
    body: Optional[str] = None  # Optional note; the view link is always included
    include_available_extras: Optional[bool] = False
    include_specification_sheet: Optional[bool] = False


class QuoteSendSmsResponse(BaseModel):
    view_url: str
    quote_email_id: int
    message: str


class OpportunityWonRequest(BaseModel):
    confirmed_value: Optional[Decimal] = None  # Optional confirmation of final value


class OpportunityLostRequest(BaseModel):
    loss_reason: str
    loss_category: "LossCategory"


class OpportunityCloseRequest(BaseModel):
    reason: Optional[str] = None  # e.g. "Another quote won"


class LeadCreate(BaseModel):
    """Create a lead. name is required unless first_name/last_name or full_name are provided."""
    name: Optional[str] = None
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    full_name: Optional[str] = None
    email: Optional[str] = None
    wrong_email_address: Optional[bool] = False
    phone: Optional[str] = None
    phone_number: Optional[str] = None
    postcode: Optional[str] = None
    description: Optional[str] = None
    product_interest: Optional[str] = None
    lead_type: Optional[LeadType] = None
    lead_source: Optional[LeadSource] = None

    @model_validator(mode="after")
    def build_name_and_phone(self):
        # Build name from aliases if not provided
        name = (self.name or "").strip()
        if not name and self.full_name:
            name = (self.full_name or "").strip()
        if not name and (self.first_name or self.last_name):
            name = f"{(self.first_name or '').strip()} {(self.last_name or '').strip()}".strip()
        if not name:
            name = "Lead"
        self.name = name
        # Use phone_number as fallback for phone
        if not (self.phone or "").strip() and (self.phone_number or "").strip():
            self.phone = (self.phone_number or "").strip()
        return self


class CustomerLeadCreate(BaseModel):
    """Create a pre-qualified lead from an existing customer. Populates from customer data."""
    description: Optional[str] = None
    product_interest: Optional[str] = None
    lead_type: Optional[LeadType] = None
    lead_source: Optional[LeadSource] = None
    scope_notes: Optional[str] = None


class LeadCustomerReassignRequest(BaseModel):
    """Link this lead to an existing customer, or omit customer_id to create a new one from the lead."""
    customer_id: Optional[int] = None


class LeadUpdate(BaseModel):
    name: Optional[str] = None
    email: Optional[str] = None
    wrong_email_address: Optional[bool] = None
    phone: Optional[str] = None
    postcode: Optional[str] = None
    description: Optional[str] = None
    timeframe: Optional[Timeframe] = None
    scope_notes: Optional[str] = None
    product_interest: Optional[str] = None
    lead_type: Optional[LeadType] = None
    lead_source: Optional[LeadSource] = None
    facebook_advert_profile_id: Optional[int] = None
    assigned_to_id: Optional[int] = None


class FacebookAdvertProfileCreate(BaseModel):
    name: str
    offer_type: Optional[str] = None
    image_url: Optional[str] = None
    is_active: bool = True


class FacebookAdvertProfileUpdate(BaseModel):
    name: Optional[str] = None
    offer_type: Optional[str] = None
    image_url: Optional[str] = None
    is_active: Optional[bool] = None


class FacebookAdvertProfileResponse(BaseModel):
    id: int
    name: str
    offer_type: Optional[str] = None
    image_url: Optional[str] = None
    is_active: bool
    created_at: datetime
    updated_at: datetime


class LeadResponse(BaseModel):
    id: int
    name: str
    email: Optional[str]
    wrong_email_address: bool = False
    phone: Optional[str]
    postcode: Optional[str]
    description: Optional[str]
    status: LeadStatus
    timeframe: Timeframe
    scope_notes: Optional[str]
    product_interest: Optional[str]
    lead_type: LeadType
    lead_source: LeadSource
    facebook_advert_profile_id: Optional[int] = None
    facebook_advert_profile: Optional[FacebookAdvertProfileResponse] = None
    assigned_to_id: Optional[int]
    customer_id: Optional[int] = None
    is_duplicate: bool = False
    primary_lead_id: Optional[int] = None
    duplicate_confidence: Optional[Decimal] = None
    duplicate_reason: Optional[str] = None
    duplicate_matched_fields: Optional[str] = None
    duplicate_detected_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime
    sla_badge: Optional[str] = None
    quote_locked: bool = False
    quote_lock_reason: Optional[dict] = None
    customer: Optional[CustomerResponse] = None
    quote_viewed: bool = False
    has_inbound_reply: bool = False
    latest_quote_temperature: Optional[QuoteTemperature] = None
    quotes_sent_count: int = 0
    archived_at: Optional[datetime] = None


class LeadListResponse(BaseModel):
    items: List[LeadResponse]
    total: int
    page: int
    page_size: int


class StatusTransitionRequest(BaseModel):
    new_status: LeadStatus
    override_reason: Optional[str] = None


class ActivityCreate(BaseModel):
    activity_type: ActivityType
    notes: Optional[str] = None


class ActivityResponse(BaseModel):
    id: int
    customer_id: Optional[int]
    activity_type: ActivityType
    notes: Optional[str]
    created_by_id: int
    created_at: datetime
    created_by_name: Optional[str] = None


class StatusHistoryResponse(BaseModel):
    id: int
    lead_id: int
    old_status: Optional[LeadStatus]
    new_status: LeadStatus
    changed_by_id: int
    override_reason: Optional[str]
    created_at: datetime
    changed_by_name: Optional[str] = None


class LeadSourceCount(BaseModel):
    source: str
    count: int
    duplicate_count: int = 0
    duplicate_rate: float = 0.0


class LeadLocationItem(BaseModel):
    """Geocoded lead location for map pins."""
    lat: float
    lng: float
    postcode: str
    count: int


class DashboardStats(BaseModel):
    total_leads: int
    new_count: int
    engaged_count: int
    qualified_count: int
    quoted_count: int
    quotes_sent_count: int
    leads_with_sent_quotes_count: int
    won_count: int
    lost_count: int
    closed_count: int
    engaged_percentage: float
    qualified_percentage: float
    leads_by_source: List[LeadSourceCount] = []


class DashboardMyActivityItem(BaseModel):
    id: int
    customer_id: Optional[int] = None
    customer_name: Optional[str] = None
    activity_type: ActivityType
    notes: Optional[str] = None
    created_at: datetime


class DashboardChannelDirectionCounts(BaseModel):
    sent: int
    received: int


class DashboardCommunicationTotals(BaseModel):
    period: str
    start_date: datetime
    end_date: datetime
    email: DashboardChannelDirectionCounts
    sms: DashboardChannelDirectionCounts
    phone: DashboardChannelDirectionCounts
    phone_answered: int
    phone_unanswered: int
    email_reply_rate_pct: float
    sms_reply_rate_pct: float
    total_sent: int
    total_received: int
    total: int


class QualifiedForQuotingItem(BaseModel):
    """Lead ready for closer to quote."""
    id: int
    name: str
    customer_name: Optional[str] = None
    updated_at: datetime
    assigned_to_id: Optional[int] = None


class QualifiedForQuotingSummary(BaseModel):
    count: int
    leads: List[QualifiedForQuotingItem] = []


# Sales Report schemas
class PipelineValueStageItem(BaseModel):
    stage: str
    count: int
    total_value: Decimal
    weighted_value: Decimal


class PipelineValueReport(BaseModel):
    period: Optional[str] = None
    start_date: Optional[datetime] = None
    end_date: Optional[datetime] = None
    generated_at: datetime
    stages: List[PipelineValueStageItem] = []
    total_value: Decimal
    total_weighted_value: Decimal


class SourcePerformanceItem(BaseModel):
    source: str
    leads_count: int
    quoted_count: int
    won_count: int
    conversion_rate: float


class SourcePerformanceReport(BaseModel):
    period: Optional[str] = None
    start_date: Optional[datetime] = None
    end_date: Optional[datetime] = None
    generated_at: datetime
    sources: List[SourcePerformanceItem] = []
    total_leads: int


class FacebookLeadConversionSummary(BaseModel):
    total_facebook_leads: int
    converted_leads: int
    conversion_rate: float  # Period throughput rate (alias of period_conversion_rate)
    period_conversion_rate: float  # Accepted in period / created in period (can exceed 100%)
    cohort_conversion_rate: float  # Created in period that ever converted / created in period
    cohort_converted_leads: int
    total_orders: int
    total_order_revenue: Decimal
    average_order_value: Decimal
    average_days_to_convert: float
    unknown_advert_profile_leads: int
    won_without_order_leads: int


class FacebookLeadConversionBreakdownItem(BaseModel):
    name: str
    leads_count: int
    converted_leads: int
    conversion_rate: float  # Period throughput rate for this group
    period_conversion_rate: float
    cohort_conversion_rate: float
    cohort_converted_leads: int
    total_orders: int
    total_revenue: Decimal
    average_order_value: Decimal
    average_days_to_convert: float


class FacebookLeadConversionRow(BaseModel):
    lead_id: int
    lead_created_at: datetime
    accepted_at: Optional[datetime] = None
    lead_name: str
    email: Optional[str] = None
    phone: Optional[str] = None
    postcode: Optional[str] = None
    lead_status: str
    lead_source: str
    advert_profile_name: str
    product_interest: Optional[str] = None
    lead_type: str
    product_type: str
    quote_number: Optional[str] = None
    order_number: Optional[str] = None
    order_created_at: Optional[datetime] = None
    order_amount: Optional[Decimal] = None
    days_to_convert: Optional[float] = None
    converted: bool
    created_in_period: bool
    converted_in_period: bool
    order_count: int
    won_without_order: bool


class FacebookLeadConversionReport(BaseModel):
    period: Optional[str] = None
    start_date: Optional[datetime] = None
    end_date: Optional[datetime] = None
    generated_at: datetime
    summary: FacebookLeadConversionSummary
    advert_breakdown: List[FacebookLeadConversionBreakdownItem] = []
    product_type_breakdown: List[FacebookLeadConversionBreakdownItem] = []
    rows: List[FacebookLeadConversionRow] = []


class CloserPerformanceItem(BaseModel):
    user_id: int
    full_name: str
    leads_assigned: int
    won_count: int
    total_revenue: Decimal


class CloserPerformanceReport(BaseModel):
    generated_at: datetime
    closers: List[CloserPerformanceItem] = []


class QuoteEngagementReport(BaseModel):
    period: Optional[str] = None
    start_date: Optional[datetime] = None
    end_date: Optional[datetime] = None
    generated_at: datetime
    sent_count: int
    viewed_count: int
    not_opened_count: int
    viewed_no_reply_count: int
    accepted_count: int
    rejected_count: int


class SalesReportMetricBlock(BaseModel):
    """Count plus money totals for one quote/order bucket."""
    count: int = 0
    total_value: Decimal = Decimal("0")
    average_value: Decimal = Decimal("0")


class SalesReportOrderRow(BaseModel):
    """One accepted order in the Sales Report period (values are ex VAT)."""
    customer_name: str
    lead_type: Optional[str] = None
    order_number: str
    total_amount: Decimal = Decimal("0")


class SalesReportPeriodMetrics(BaseModel):
    """Sales Report metrics for one date window."""
    label: str
    start_date: datetime
    end_date: datetime
    leads_count: int = 0
    qualified_count: int = 0
    quotes_created: SalesReportMetricBlock = SalesReportMetricBlock()
    quotes_sent: SalesReportMetricBlock = SalesReportMetricBlock()
    quotes_accepted: SalesReportMetricBlock = SalesReportMetricBlock()
    quotes_rejected: SalesReportMetricBlock = SalesReportMetricBlock()
    quotes_lost: SalesReportMetricBlock = SalesReportMetricBlock()
    quotes_closed: SalesReportMetricBlock = SalesReportMetricBlock()


class SalesReport(BaseModel):
    period: Optional[str] = None
    period_label: str
    generated_at: datetime
    start_date: datetime
    end_date: datetime
    leads_count: int = 0
    qualified_count: int = 0
    quotes_created: SalesReportMetricBlock = SalesReportMetricBlock()
    quotes_sent: SalesReportMetricBlock = SalesReportMetricBlock()
    quotes_accepted: SalesReportMetricBlock = SalesReportMetricBlock()
    quotes_rejected: SalesReportMetricBlock = SalesReportMetricBlock()
    quotes_lost: SalesReportMetricBlock = SalesReportMetricBlock()
    quotes_closed: SalesReportMetricBlock = SalesReportMetricBlock()
    orders: List[SalesReportOrderRow] = []
    comparison: Optional[SalesReportPeriodMetrics] = None


class DiscountUsageRow(BaseModel):
    """One quote-level discount total (offered) or accepted order (taken).

    Multiple QuoteDiscount lines on the same quote are aggregated into a single row.
    ``quote_discount_id`` is the minimum line id among the aggregated rows.
    """
    quote_discount_id: int
    quote_id: int
    customer_name: str
    quote_number: str
    order_number: Optional[str] = None
    order_id: Optional[int] = None
    order_value: Decimal = Decimal("0")  # pre-discount quote/order subtotal
    discount_name: str
    discount_amount: Decimal = Decimal("0")
    event_date: datetime


class DiscountUsageSummary(BaseModel):
    offered_count: int = 0
    offered_total: Decimal = Decimal("0")
    offered_quote_count: int = 0
    taken_count: int = 0
    taken_total: Decimal = Decimal("0")
    taken_order_count: int = 0


class DiscountUsageReport(BaseModel):
    period: Optional[str] = None
    period_label: str
    generated_at: datetime
    start_date: datetime
    end_date: datetime
    summary: DiscountUsageSummary
    offered: List[DiscountUsageRow] = []
    taken: List[DiscountUsageRow] = []


class UnreadSmsMessageItem(BaseModel):
    """Single unread SMS for dashboard list."""
    id: int
    customer_id: int
    customer_name: str
    body: str  # snippet, full or truncated
    received_at: Optional[datetime] = None
    from_phone: str


class UnreadSmsSummary(BaseModel):
    count: int
    messages: List[UnreadSmsMessageItem] = []


class MessengerCreate(BaseModel):
    customer_id: int
    to_psid: Optional[str] = None  # If omitted, use customer's messenger_psid
    body: str


class MessengerResponse(BaseModel):
    id: int
    customer_id: int
    lead_id: Optional[int] = None
    direction: MessengerDirection
    from_psid: str
    to_psid: Optional[str] = None
    body: str
    facebook_mid: Optional[str] = None
    sent_at: Optional[datetime] = None
    received_at: Optional[datetime] = None
    read_at: Optional[datetime] = None
    created_by_id: Optional[int] = None
    created_at: datetime
    created_by_name: Optional[str] = None


class UnreadMessengerMessageItem(BaseModel):
    id: int
    customer_id: int
    customer_name: str
    body: str
    received_at: Optional[datetime] = None
    from_psid: str


class UnreadMessengerSummary(BaseModel):
    count: int
    messages: List[UnreadMessengerMessageItem] = []


class UnreadEmailSummary(BaseModel):
    count: int


class UnreadCountsSummary(BaseModel):
    """Header badge totals without hydrating message lists."""
    sms: int
    messenger: int
    email: int


class UnreadByCustomerItem(BaseModel):
    """Per-customer unread message count (SMS + Messenger)."""
    customer_id: int
    unread_count: int


class CustomerUnreadChannels(BaseModel):
    """Per-channel unread counts for one customer (received, read_at IS NULL)."""
    sms_unread: int
    messenger_unread: int
    email_unread: int


class ChannelDirectionCounts(BaseModel):
    sent: int
    received: int


class CustomerCommunicationStats(BaseModel):
    email: ChannelDirectionCounts
    sms: ChannelDirectionCounts
    phone: ChannelDirectionCounts
    phone_answered: int = 0
    phone_unanswered: int = 0


PRODUCT_UNIT_VALUES = ("Per Box", "Unit", "Set")


class ProductCreate(BaseModel):
    name: str
    description: Optional[str] = None
    category: ProductCategory
    subcategory: Optional[str] = None
    is_extra: bool = False
    allow_trade_dealer_sale: bool = False
    base_price: Decimal
    unit: str = "Unit"
    sku: Optional[str] = None
    image_url: Optional[str] = None
    specifications: Optional[str] = None
    size: Optional[str] = None
    height: Optional[str] = None
    floor_plan_url: Optional[str] = None
    width: Optional[Decimal] = None
    length: Optional[Decimal] = None
    configurator_width: Optional[Decimal] = None
    configurator_length: Optional[Decimal] = None
    configurator_front_face: Optional[ConfiguratorFrontFace] = None
    configurator_connection_profile: Optional[ConfiguratorConnectionProfile] = None
    configurator_is_corner_box: bool = False
    configurator_is_starter_box: bool = False
    allow_in_configurator: bool = False
    configurator_per_box: bool = False
    installation_hours: Optional[Decimal] = None
    boxes_per_product: Optional[int] = None  # Number of boxes per product (optional; used in installation calculation)
    optional_extras: Optional[List[int]] = None  # List of product IDs that are optional extras

    @field_validator("unit")
    @classmethod
    def unit_must_be_allowed(cls, v: str) -> str:
        if v not in PRODUCT_UNIT_VALUES:
            raise ValueError(f'unit must be one of: {", ".join(PRODUCT_UNIT_VALUES)}')
        return v


class ProductUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    category: Optional[ProductCategory] = None
    subcategory: Optional[str] = None
    is_extra: Optional[bool] = None
    allow_trade_dealer_sale: Optional[bool] = None
    base_price: Optional[Decimal] = None
    unit: Optional[str] = None
    sku: Optional[str] = None
    is_active: Optional[bool] = None
    image_url: Optional[str] = None
    specifications: Optional[str] = None
    size: Optional[str] = None
    height: Optional[str] = None
    floor_plan_url: Optional[str] = None
    width: Optional[Decimal] = None
    length: Optional[Decimal] = None
    configurator_width: Optional[Decimal] = None
    configurator_length: Optional[Decimal] = None
    configurator_front_face: Optional[ConfiguratorFrontFace] = None
    configurator_connection_profile: Optional[ConfiguratorConnectionProfile] = None
    configurator_is_corner_box: Optional[bool] = None
    configurator_is_starter_box: Optional[bool] = None
    allow_in_configurator: Optional[bool] = None
    configurator_per_box: Optional[bool] = None
    installation_hours: Optional[Decimal] = None
    boxes_per_product: Optional[int] = None
    optional_extras: Optional[List[int]] = None  # List of product IDs that are optional extras

    @field_validator("unit")
    @classmethod
    def unit_must_be_allowed(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        if v not in PRODUCT_UNIT_VALUES:
            raise ValueError(f'unit must be one of: {", ".join(PRODUCT_UNIT_VALUES)}')
        return v


class ProductResponse(BaseModel):
    id: int
    name: str
    description: Optional[str]
    category: ProductCategory
    subcategory: Optional[str]
    is_extra: bool
    allow_trade_dealer_sale: bool
    base_price: Decimal
    unit: str
    sku: Optional[str]
    is_active: bool
    image_url: Optional[str]
    specifications: Optional[str]
    size: Optional[str] = None
    height: Optional[str] = None
    floor_plan_url: Optional[str] = None
    width: Optional[Decimal] = None
    length: Optional[Decimal] = None
    configurator_width: Optional[Decimal] = None
    configurator_length: Optional[Decimal] = None
    configurator_front_face: Optional[ConfiguratorFrontFace] = None
    configurator_connection_profile: Optional[ConfiguratorConnectionProfile] = None
    configurator_is_corner_box: bool = False
    configurator_is_starter_box: bool = False
    allow_in_configurator: bool = False
    configurator_per_box: bool = False
    installation_hours: Optional[Decimal] = None
    boxes_per_product: Optional[int] = None
    production_product_id: Optional[int] = None  # Production finished-product id when synced
    is_production_synced: bool = False
    production_pushed_at: Optional[datetime] = None
    optional_extras: Optional[List["ProductResponse"]] = None  # Nested optional extras
    created_at: datetime
    updated_at: datetime
    
    class Config:
        from_attributes = True
        json_encoders = {
            Decimal: str
        }


class ProductImportPayload(BaseModel):
    """Payload for product import from production app."""

    product_id: Optional[int] = None  # Production app's product ID for sync
    name: str
    description: Optional[str] = None
    price_ex_vat: Decimal
    install_hours: Decimal
    number_of_boxes: Decimal  # Accepted as number; validated and stored as int
    product_type: Optional[str] = None  # e.g. "extra" vs "product"; maps to Product.is_extra
    category: Optional[str] = None  # Optional explicit LeadLock category: stables|sheds|cabins
    parent_product_id: Optional[int] = None  # Production main product id when this row is an optional extra; links via ProductOptionalExtra
    gross_margin_pct: Optional[Decimal] = None  # Per-product override; when set, used instead of company product_import_gross_margin_pct

    @field_validator("product_type", mode="before")
    @classmethod
    def normalize_product_type(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        if isinstance(v, str):
            s = v.strip()
            return s if s else None
        return v

    @field_validator("category", mode="before")
    @classmethod
    def normalize_category(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("category must be a string")
        normalized = v.strip().lower()
        if not normalized:
            return None
        if normalized in {"stables", "sheds", "cabins"}:
            return normalized
        raise ValueError("category must be one of: stables, sheds, cabins")

    @field_validator("price_ex_vat")
    @classmethod
    def price_non_negative(cls, v: Decimal) -> Decimal:
        if v < 0:
            raise ValueError("price_ex_vat must be >= 0")
        return v

    @field_validator("install_hours")
    @classmethod
    def install_hours_non_negative(cls, v: Decimal) -> Decimal:
        if v < 0:
            raise ValueError("install_hours must be >= 0")
        return v

    @field_validator("number_of_boxes")
    @classmethod
    def number_of_boxes_non_negative(cls, v: Decimal) -> Decimal:
        if v < 0:
            raise ValueError("number_of_boxes must be >= 0")
        return v

    @field_validator("gross_margin_pct")
    @classmethod
    def gross_margin_pct_range(cls, v: Optional[Decimal]) -> Optional[Decimal]:
        if v is None:
            return None
        if v < 0 or v >= 100:
            raise ValueError("gross_margin_pct must be >= 0 and < 100")
        return v


class ProductImportResponse(BaseModel):
    """Response for product import endpoint."""

    success: bool = True
    product_id: str


class ProductImportBatchPayload(BaseModel):
    """Batch product import from production app. Items are validated one-by-one."""

    products: List[dict] = Field(min_length=1)


class ProductImportBatchItemResult(BaseModel):
    """Per-product result for batch import."""

    success: bool
    production_product_id: Optional[int] = None
    product_id: Optional[str] = None  # LeadLock product id
    error: Optional[str] = None


class ProductImportBatchResponse(BaseModel):
    """Response for batch product import endpoint."""

    success: bool = True
    results: List[ProductImportBatchItemResult]


class WorkOrderStatusUpdatePayload(BaseModel):
    """Payload for production → LeadLock install/payment status updates."""

    order_id: int
    installation_booked: Optional[bool] = None
    installation_scheduled_at: Optional[datetime] = None
    installation_scheduled_end_at: Optional[datetime] = None
    installation_completed: Optional[bool] = None
    deposit_paid: Optional[bool] = None
    balance_paid: Optional[bool] = None
    paid_in_full: Optional[bool] = None


class WorkOrderStatusUpdateResponse(BaseModel):
    """Response for work-order status webhook."""

    success: bool = True
    updated: bool = False
    order_id: int
    order_number: Optional[str] = None


class CompanySettingsCreate(BaseModel):
    company_name: str
    trading_name: Optional[str] = None
    company_registration_number: Optional[str] = None
    vat_number: Optional[str] = None
    address_line1: Optional[str] = None
    address_line2: Optional[str] = None
    city: Optional[str] = None
    county: Optional[str] = None
    postcode: Optional[str] = None
    country: str = "United Kingdom"
    phone: Optional[str] = None
    email: Optional[str] = None
    website: Optional[str] = None
    logo_filename: str = "logo1.jpg"
    logo_url: Optional[str] = None
    footer_logo_url: Optional[str] = None
    default_terms_and_conditions: Optional[str] = None
    default_specification_sheet: Optional[str] = None
    default_specification_sheet_url: Optional[str] = None
    email_disclaimer: Optional[str] = None
    default_email_signature: Optional[str] = None  # HTML; used for sends without a user_id
    hourly_install_rate: Optional[Decimal] = None
    installation_lead_time: Optional[InstallationLeadTime] = None
    installation_lead_time_stables: Optional[InstallationLeadTime] = None
    installation_lead_time_sheds: Optional[InstallationLeadTime] = None
    installation_lead_time_cabins: Optional[InstallationLeadTime] = None
    distance_before_overnight_miles: Optional[Decimal] = None
    cost_per_mile: Optional[Decimal] = None
    hotel_allowance_per_night: Optional[Decimal] = None
    meal_allowance_per_day: Optional[Decimal] = None
    average_speed_mph: Optional[Decimal] = None
    install_quote_margin_pct: Optional[Decimal] = None  # Margin % added to install quote cost; default 30
    product_import_gross_margin_pct: Optional[Decimal] = None
    sms_bot_mode: Optional[SmsBotMode] = None
    sms_bot_timezone: Optional[str] = None
    sms_bot_business_hours_json: Optional[str] = None
    sms_bot_fallback_message: Optional[str] = None
    sms_bot_max_replies_per_thread: Optional[int] = None
    sms_bot_pause_minutes_after_handover: Optional[int] = None
    sms_bot_system_instructions: Optional[str] = None
    duplicate_sms_template_id: Optional[int] = None
    duplicate_sms_cooldown_days: Optional[int] = 7
    auto_close_duplicate_leads: Optional[bool] = True
    bank_name: Optional[str] = None
    bank_account_name: Optional[str] = None
    account_number: Optional[str] = None
    sort_code: Optional[str] = None
    default_payment_link_url: Optional[str] = None
    require_engagement_proof: Optional[bool] = None
    review_request_delay_days: Optional[int] = 3
    review_google_url: Optional[str] = None
    review_facebook_url: Optional[str] = None
    review_trustpilot_url: Optional[str] = None
    review_request_customer_outreach_enabled: Optional[bool] = False
    review_request_outreach_channel: Optional[str] = "sms"
    review_request_sms_template_id: Optional[int] = None
    review_request_email_template_id: Optional[int] = None
    review_returning_customer_enabled: Optional[bool] = True
    review_free_gift_title: Optional[str] = None
    review_free_gift_terms: Optional[str] = None
    review_returning_sms_template_id: Optional[int] = None
    review_returning_email_template_id: Optional[int] = None
    review_prize_draw_enabled: Optional[bool] = False
    review_prize_draw_title: Optional[str] = None
    review_prize_draw_terms: Optional[str] = None
    review_prize_draw_min_platforms: Optional[int] = 2
    review_prize_draw_congratulations_sms_template_id: Optional[int] = None
    review_prize_draw_congratulations_email_template_id: Optional[int] = None
    review_prize_draw_congratulations_banner_url: Optional[str] = None
    weekly_plan_max_items: Optional[int] = 100


class CompanySettingsUpdate(BaseModel):
    company_name: Optional[str] = None
    trading_name: Optional[str] = None
    company_registration_number: Optional[str] = None
    vat_number: Optional[str] = None
    address_line1: Optional[str] = None
    address_line2: Optional[str] = None
    city: Optional[str] = None
    county: Optional[str] = None
    postcode: Optional[str] = None
    country: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    website: Optional[str] = None
    logo_filename: Optional[str] = None
    logo_url: Optional[str] = None
    footer_logo_url: Optional[str] = None
    default_terms_and_conditions: Optional[str] = None
    default_specification_sheet: Optional[str] = None
    default_specification_sheet_url: Optional[str] = None
    email_disclaimer: Optional[str] = None
    default_email_signature: Optional[str] = None
    hourly_install_rate: Optional[Decimal] = None
    installation_lead_time: Optional[InstallationLeadTime] = None
    installation_lead_time_stables: Optional[InstallationLeadTime] = None
    installation_lead_time_sheds: Optional[InstallationLeadTime] = None
    installation_lead_time_cabins: Optional[InstallationLeadTime] = None
    distance_before_overnight_miles: Optional[Decimal] = None
    cost_per_mile: Optional[Decimal] = None
    hotel_allowance_per_night: Optional[Decimal] = None
    meal_allowance_per_day: Optional[Decimal] = None
    average_speed_mph: Optional[Decimal] = None
    install_quote_margin_pct: Optional[Decimal] = None  # Margin % added to install quote cost; default 30
    product_import_gross_margin_pct: Optional[Decimal] = None
    sms_bot_mode: Optional[SmsBotMode] = None
    sms_bot_timezone: Optional[str] = None
    sms_bot_business_hours_json: Optional[str] = None
    sms_bot_fallback_message: Optional[str] = None
    sms_bot_max_replies_per_thread: Optional[int] = None
    sms_bot_pause_minutes_after_handover: Optional[int] = None
    sms_bot_system_instructions: Optional[str] = None
    duplicate_sms_template_id: Optional[int] = None
    duplicate_sms_cooldown_days: Optional[int] = None
    auto_close_duplicate_leads: Optional[bool] = None
    bank_name: Optional[str] = None
    bank_account_name: Optional[str] = None
    account_number: Optional[str] = None
    sort_code: Optional[str] = None
    default_payment_link_url: Optional[str] = None
    require_engagement_proof: Optional[bool] = None
    review_request_delay_days: Optional[int] = None
    review_google_url: Optional[str] = None
    review_facebook_url: Optional[str] = None
    review_trustpilot_url: Optional[str] = None
    review_request_customer_outreach_enabled: Optional[bool] = None
    review_request_outreach_channel: Optional[str] = None
    review_request_sms_template_id: Optional[int] = None
    review_request_email_template_id: Optional[int] = None
    review_returning_customer_enabled: Optional[bool] = None
    review_free_gift_title: Optional[str] = None
    review_free_gift_terms: Optional[str] = None
    review_returning_sms_template_id: Optional[int] = None
    review_returning_email_template_id: Optional[int] = None
    review_prize_draw_enabled: Optional[bool] = None
    review_prize_draw_title: Optional[str] = None
    review_prize_draw_terms: Optional[str] = None
    review_prize_draw_min_platforms: Optional[int] = None
    review_prize_draw_congratulations_sms_template_id: Optional[int] = None
    review_prize_draw_congratulations_email_template_id: Optional[int] = None
    review_prize_draw_congratulations_banner_url: Optional[str] = None
    weekly_plan_max_items: Optional[int] = None


class CompanySettingsBankDetailsRevealResponse(BaseModel):
    account_number: Optional[str] = None
    sort_code: Optional[str] = None


class CompanySettingsResponse(BaseModel):
    id: int
    company_name: str
    trading_name: Optional[str]
    company_registration_number: Optional[str]
    vat_number: Optional[str]
    address_line1: Optional[str]
    address_line2: Optional[str]
    city: Optional[str]
    county: Optional[str]
    postcode: Optional[str]
    country: str
    phone: Optional[str]
    email: Optional[str]
    website: Optional[str]
    logo_filename: str
    logo_url: Optional[str] = None
    footer_logo_url: Optional[str] = None
    default_terms_and_conditions: Optional[str]
    default_specification_sheet: Optional[str] = None
    default_specification_sheet_url: Optional[str] = None
    email_disclaimer: Optional[str] = None
    default_email_signature: Optional[str] = None
    hourly_install_rate: Optional[Decimal] = None
    installation_lead_time: Optional[InstallationLeadTime] = None
    installation_lead_time_stables: Optional[InstallationLeadTime] = None
    installation_lead_time_sheds: Optional[InstallationLeadTime] = None
    installation_lead_time_cabins: Optional[InstallationLeadTime] = None
    distance_before_overnight_miles: Optional[Decimal] = None
    cost_per_mile: Optional[Decimal] = None
    hotel_allowance_per_night: Optional[Decimal] = None
    meal_allowance_per_day: Optional[Decimal] = None
    average_speed_mph: Optional[Decimal] = None
    install_quote_margin_pct: Optional[Decimal] = None  # Margin % added to install quote cost; default 30
    product_import_gross_margin_pct: Optional[Decimal] = None
    sms_bot_mode: SmsBotMode = SmsBotMode.OFF
    sms_bot_timezone: str = "Europe/London"
    sms_bot_business_hours_json: Optional[str] = None
    sms_bot_fallback_message: Optional[str] = None
    sms_bot_max_replies_per_thread: int = 3
    sms_bot_pause_minutes_after_handover: int = 720
    sms_bot_system_instructions: Optional[str] = None
    duplicate_sms_template_id: Optional[int] = None
    duplicate_sms_cooldown_days: int = 7
    auto_close_duplicate_leads: bool = True
    bank_name: Optional[str] = None
    bank_account_name: Optional[str] = None
    account_number: Optional[str] = None
    sort_code: Optional[str] = None
    account_number_set: bool = False
    sort_code_set: bool = False
    default_payment_link_url: Optional[str] = None
    require_engagement_proof: Optional[bool] = None
    review_request_delay_days: int = 3
    review_google_url: Optional[str] = None
    review_facebook_url: Optional[str] = None
    review_trustpilot_url: Optional[str] = None
    review_request_customer_outreach_enabled: bool = False
    review_request_outreach_channel: str = "sms"
    review_request_sms_template_id: Optional[int] = None
    review_request_email_template_id: Optional[int] = None
    review_returning_customer_enabled: bool = True
    review_free_gift_title: Optional[str] = None
    review_free_gift_terms: Optional[str] = None
    review_returning_sms_template_id: Optional[int] = None
    review_returning_email_template_id: Optional[int] = None
    review_prize_draw_enabled: bool = False
    review_prize_draw_title: Optional[str] = None
    review_prize_draw_terms: Optional[str] = None
    review_prize_draw_min_platforms: int = 2
    review_prize_draw_congratulations_sms_template_id: Optional[int] = None
    review_prize_draw_congratulations_email_template_id: Optional[int] = None
    review_prize_draw_congratulations_banner_url: Optional[str] = None
    weekly_plan_max_items: int = 100
    updated_at: datetime


class DeliveryInstallEstimateRequest(BaseModel):
    customer_postcode: str
    installation_hours: float
    number_of_boxes: Optional[int] = None  # Delivery-only: ceil(boxes / 3) trailer trips
    delivery_only: bool = False  # True: 1 driver, 1hr unload, single round-trip mileage per trip


class DeliveryInstallEstimateResponse(BaseModel):
    distance_miles: float
    travel_time_hours_one_way: float
    fitting_days: int
    requires_overnight: bool
    nights_away: int
    cost_mileage: Optional[Decimal] = None
    cost_labour: Optional[Decimal] = None
    cost_hotel: Optional[Decimal] = None
    cost_meals: Optional[Decimal] = None
    cost_total: Decimal
    settings_incomplete: bool = False  # True if some costs could not be calculated
    delivery_only: bool = False
    delivery_trips: int = 1
    number_of_boxes: Optional[int] = None
    factory_postcode: str = ""
    customer_postcode: str = ""
    round_trips: int = 1
    cost_per_mile: Optional[Decimal] = None


class QuoteItemCreate(BaseModel):
    product_id: Optional[int] = None
    description: str
    quantity: Decimal
    unit_price: Decimal
    is_custom: bool = False
    sort_order: int = 0
    parent_index: Optional[int] = None  # Index of parent item (0-based) when this is an optional extra; backend sets parent_quote_item_id
    line_type: Optional[QuoteItemLineType] = None  # DELIVERY or INSTALLATION; excluded from PRODUCT-scope discount
    include_in_building_discount: bool = True  # False = exclude from PRODUCT-scope ("building items only") discounts
    installation_hours: Optional[Decimal] = None  # Per-unit install hours for custom lines only

    @field_validator("installation_hours")
    @classmethod
    def installation_hours_non_negative(cls, v: Optional[Decimal]) -> Optional[Decimal]:
        if v is not None and v < 0:
            raise ValueError("installation_hours must be >= 0")
        return v

    @model_validator(mode="after")
    def validate_negative_unit_price_scope(self) -> "QuoteItemCreate":
        if self.unit_price >= 0:
            return self
        is_custom_line = self.is_custom or self.product_id is None
        if not is_custom_line:
            raise ValueError("unit_price must be >= 0 for catalog product lines")
        if self.line_type in (QuoteItemLineType.DELIVERY, QuoteItemLineType.INSTALLATION):
            raise ValueError("unit_price must be >= 0 for delivery and installation lines")
        return self


class QuoteItemResponse(BaseModel):
    id: int
    quote_id: int
    product_id: Optional[int]
    parent_quote_item_id: Optional[int] = None
    description: str
    quantity: Decimal
    unit_price: Decimal
    line_total: Decimal
    discount_amount: Decimal
    final_line_total: Decimal
    sort_order: int
    is_custom: bool
    line_type: Optional[QuoteItemLineType] = None
    include_in_building_discount: bool = True
    installation_hours: Optional[Decimal] = None


class QuoteCreate(BaseModel):
    customer_id: Optional[int] = None  # Can be None during migration
    lead_id: int  # Required: Lead (enquiry) this quote was generated from (must belong to customer_id)
    quote_number: Optional[str] = None  # Auto-generated if not provided
    version: int = 1
    valid_until: Optional[datetime] = None
    terms_and_conditions: Optional[str] = None
    specification_sheet: Optional[str] = None
    notes: Optional[str] = None
    deposit_amount: Optional[Decimal] = None  # Optional deposit amount inc VAT (defaults: 20% staff sheds, else 50% of total inc VAT)
    items: List[QuoteItemCreate]
    discount_template_ids: Optional[List[int]] = None  # List of discount template IDs to apply
    temperature: Optional[QuoteTemperature] = None
    include_spec_sheets: bool = True  # Include product spec sheets when generating quote PDF
    include_specification_sheet: bool = False  # Include standard spec sheet when sending quote
    include_available_optional_extras: bool = False  # Show extras not on quote in customer view/PDF
    include_delivery_installation_contact_note: bool = False  # Footer re delivery/install contact
    displayed_optional_extra_ids: Optional[List[int]] = None  # Show on PDF/view only (not line items)
    fulfillment_method: QuoteFulfillmentMethod = QuoteFulfillmentMethod.DELIVERY
    use_alternate_delivery_address: bool = False
    delivery_address_line1: Optional[str] = None
    delivery_address_line2: Optional[str] = None
    delivery_city: Optional[str] = None
    delivery_county: Optional[str] = None
    delivery_postcode: Optional[str] = None
    delivery_country: Optional[str] = "United Kingdom"
    delivery_location_notes: Optional[str] = None
    delivery_what3words: Optional[str] = None
    # When True, skip QUALIFIED→QUOTED until POST /quotes/{id}/apply-qualified-to-quoted (e.g. placeholder bootstrap draft)
    defer_qualified_to_quoted_transition: bool = False


class QuoteDraftUpdate(BaseModel):
    """Update draft quote: items, metadata, and discounts. Only allowed when status is DRAFT."""
    valid_until: Optional[datetime] = None
    terms_and_conditions: Optional[str] = None
    specification_sheet: Optional[str] = None
    notes: Optional[str] = None
    deposit_amount: Optional[Decimal] = None  # inc VAT
    items: List[QuoteItemCreate]
    discount_template_ids: Optional[List[int]] = None
    temperature: Optional[QuoteTemperature] = None
    include_spec_sheets: Optional[bool] = None  # Include product spec sheets when generating quote PDF
    include_specification_sheet: Optional[bool] = None  # Include standard spec sheet when sending quote
    include_available_optional_extras: Optional[bool] = None  # Show extras not on quote in customer view/PDF
    include_delivery_installation_contact_note: Optional[bool] = None  # Footer re delivery/install contact
    displayed_optional_extra_ids: Optional[List[int]] = None  # Show on PDF/view only (not line items)
    fulfillment_method: Optional[QuoteFulfillmentMethod] = None
    use_alternate_delivery_address: Optional[bool] = None
    delivery_address_line1: Optional[str] = None
    delivery_address_line2: Optional[str] = None
    delivery_city: Optional[str] = None
    delivery_county: Optional[str] = None
    delivery_postcode: Optional[str] = None
    delivery_country: Optional[str] = None
    delivery_location_notes: Optional[str] = None
    delivery_what3words: Optional[str] = None


class AwaitingPlanningPermissionUpdate(BaseModel):
    """Toggle the awaiting planning permission flag."""

    awaiting_planning_permission: bool
    note: Optional[str] = None
    expected_decision_date: Optional[date] = None


class QuoteUpdate(BaseModel):
    status: Optional["QuoteStatus"] = None
    valid_until: Optional[datetime] = None
    terms_and_conditions: Optional[str] = None
    specification_sheet: Optional[str] = None
    notes: Optional[str] = None
    deposit_amount: Optional[Decimal] = None  # inc VAT
    include_spec_sheets: Optional[bool] = None  # Include product spec sheets when generating quote PDF
    include_specification_sheet: Optional[bool] = None  # Include standard spec sheet when sending quote
    include_available_optional_extras: Optional[bool] = None  # Show extras not on quote in customer view/PDF
    include_delivery_installation_contact_note: Optional[bool] = None  # Footer re delivery/install contact
    # Opportunity fields
    opportunity_stage: Optional["OpportunityStage"] = None
    close_probability: Optional[Decimal] = None
    expected_close_date: Optional[datetime] = None
    next_action: Optional[str] = None
    next_action_due_date: Optional[datetime] = None
    owner_id: Optional[int] = None
    temperature: Optional[QuoteTemperature] = None


class QuoteResponse(BaseModel):
    id: int
    customer_id: Optional[int] = None
    customer_name: Optional[str] = None
    lead_id: Optional[int] = None
    lead_name: Optional[str] = None
    lead_type: Optional[LeadType] = None
    quote_number: str
    version: int
    status: QuoteStatus
    subtotal: Decimal
    discount_total: Decimal
    total_amount: Decimal
    deposit_amount: Decimal
    balance_amount: Decimal
    currency: str
    valid_until: Optional[datetime]
    terms_and_conditions: Optional[str]
    specification_sheet: Optional[str] = None
    resolved_specification_sheet_text: Optional[str] = None
    company_specification_sheet_url: Optional[str] = None
    has_specification_sheet_content: bool = False
    notes: Optional[str]
    created_by_id: int
    sent_at: Optional[datetime]
    viewed_at: Optional[datetime]  # First viewed at
    last_viewed_at: Optional[datetime] = None  # Last viewed at
    accepted_at: Optional[datetime]
    on_hold_at: Optional[datetime] = None  # Customer replied HOLD via SMS
    created_at: datetime
    updated_at: datetime
    # Planning permission flag
    awaiting_planning_permission: bool = False
    awaiting_planning_permission_set_by_id: Optional[int] = None
    awaiting_planning_permission_set_at: Optional[datetime] = None
    awaiting_planning_permission_note: Optional[str] = None
    awaiting_planning_permission_expected_decision_date: Optional[date] = None
    # Computed VAT (all amounts above are Ex VAT @ 20%)
    vat_amount: Optional[Decimal] = None
    total_amount_inc_vat: Optional[Decimal] = None
    deposit_amount_inc_vat: Optional[Decimal] = None
    balance_amount_inc_vat: Optional[Decimal] = None
    items: List[QuoteItemResponse] = []
    discounts: List["QuoteDiscountResponse"] = []
    # Opportunity fields
    opportunity_stage: Optional["OpportunityStage"] = None
    close_probability: Optional[Decimal] = None
    expected_close_date: Optional[datetime] = None
    next_action: Optional[str] = None
    next_action_due_date: Optional[datetime] = None
    loss_reason: Optional[str] = None
    loss_category: Optional["LossCategory"] = None
    owner_id: Optional[int] = None
    temperature: Optional[QuoteTemperature] = None
    include_spec_sheets: bool = True  # Include product spec sheets when generating quote PDF
    include_specification_sheet: bool = False  # Include standard spec sheet when sending quote
    include_available_optional_extras: bool = False  # Show extras not on quote in customer view/PDF
    include_delivery_installation_contact_note: bool = False  # Footer re delivery/install contact
    displayed_optional_extra_ids: List[int] = []  # Show on PDF/view only (not line items)
    fulfillment_method: QuoteFulfillmentMethod = QuoteFulfillmentMethod.DELIVERY
    use_alternate_delivery_address: bool = False
    delivery_address_line1: Optional[str] = None
    delivery_address_line2: Optional[str] = None
    delivery_city: Optional[str] = None
    delivery_county: Optional[str] = None
    delivery_postcode: Optional[str] = None
    delivery_country: Optional[str] = None
    delivery_location_notes: Optional[str] = None
    delivery_what3words: Optional[str] = None
    total_open_count: int = 0  # Total times quote view link was opened (across all sends)
    order_id: Optional[int] = None  # Order ID when quote is accepted (for View order link)
    customer_last_interacted_at: Optional[datetime] = None  # Last Activity date for this customer
    archived_at: Optional[datetime] = None
    dealer_customer_name: Optional[str] = None
    dealer_customer_email: Optional[str] = None
    dealer_customer_phone: Optional[str] = None
    dealer_customer_address: Optional[str] = None
    dealer_customer_postcode: Optional[str] = None
    # List / engagement (optional; set on paginated quote list)
    lead_quotes_sent_count: Optional[int] = None
    customer_replied_since_quote_sent: bool = False
    inbound_count_since_quote_sent: int = 0
    payment_link_url: Optional[str] = None


class QuoteListResponse(BaseModel):
    items: List[QuoteResponse]
    total: int
    page: int
    page_size: int


class QuoteEmailResponse(BaseModel):
    id: int
    quote_id: int
    to_email: str
    subject: str
    sent_at: datetime
    opened_at: Optional[datetime]
    clicked_at: Optional[datetime]
    open_count: int = 0


class PublicQuoteViewItemResponse(BaseModel):
    """Line item for public quote view (no internal IDs)."""
    description: str
    quantity: Decimal
    unit_price: Decimal
    line_total: Decimal
    final_line_total: Decimal
    sort_order: int


class AvailableExtraResponse(BaseModel):
    """Optional extra available for products in the quote (not already quoted)."""
    name: str
    base_price: Decimal


class PublicQuoteDiscountLineResponse(BaseModel):
    """Named discount line for public quotation (aggregated by description)."""
    description: str
    discount_amount: Decimal


class PublicQuoteCompanyDisplay(BaseModel):
    """Company display info for public quote view header (logo + contact)."""
    trading_name: Optional[str] = None
    logo_url: Optional[str] = None
    address_line1: Optional[str] = None
    address_line2: Optional[str] = None
    city: Optional[str] = None
    county: Optional[str] = None
    postcode: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    website: Optional[str] = None
    bank_name: Optional[str] = None
    bank_account_name: Optional[str] = None
    sort_code: Optional[str] = None
    account_number: Optional[str] = None


class PublicLayoutBoxResponse(BaseModel):
    """Resolved box footprint for customer layout diagram (no product IDs)."""
    id: str
    label: str
    x: Decimal
    y: Decimal
    rotation: int
    width: Decimal
    length: Decimal
    is_corner_box: bool = False
    front_face: Optional[str] = None
    connection_profile: Optional[str] = None
    blocked_front_m: Optional[Decimal] = None


class PublicQuoteLayoutResponse(BaseModel):
    """Saved configurator layout for public quote view / PDF."""
    name: Optional[str] = None
    boxes: List[PublicLayoutBoxResponse] = Field(default_factory=list)


class PublicQuoteDeliveryLocationResponse(BaseModel):
    """Delivery location shown on public quote view when alternate address is set."""
    address: str
    postcode: str
    notes: Optional[str] = None
    what3words: Optional[str] = None


class PublicQuoteViewResponse(BaseModel):
    """Quote payload for public view page (no auth)."""
    quote_number: str
    order_number: Optional[str] = None
    customer_name: str
    currency: str
    valid_until: Optional[datetime]
    subtotal: Decimal
    discount_total: Decimal
    discount_lines: List[PublicQuoteDiscountLineResponse] = Field(default_factory=list)
    total_amount: Decimal
    deposit_amount: Decimal
    balance_amount: Decimal
    vat_amount: Optional[Decimal] = None
    total_amount_inc_vat: Optional[Decimal] = None
    items: List[PublicQuoteViewItemResponse]
    terms_and_conditions: Optional[str] = None
    specification_sheet: Optional[str] = None
    specification_sheet_image_url: Optional[str] = None
    show_specification_sheet: bool = False
    company_display: Optional[PublicQuoteCompanyDisplay] = None
    available_optional_extras: Optional[List[AvailableExtraResponse]] = None
    delivery_installation_contact_note: Optional[str] = None  # Full text when quote opts in
    fulfillment_method: QuoteFulfillmentMethod = QuoteFulfillmentMethod.DELIVERY
    delivery_location: Optional[PublicQuoteDeliveryLocationResponse] = None
    layout: Optional[PublicQuoteLayoutResponse] = None


class QuoteSendRequest(BaseModel):
    to_email: str
    subject: Optional[str] = None
    message: Optional[str] = None  # Additional message in email body


class DiscountTemplateCreate(BaseModel):
    name: str
    description: Optional[str] = None
    discount_type: DiscountType
    discount_value: Decimal
    scope: DiscountScope
    is_giveaway: Optional[bool] = False
    max_uses: Optional[int] = Field(default=None, ge=1)
    expires_at: Optional[datetime] = None


class DiscountTemplateUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    discount_type: Optional[DiscountType] = None
    discount_value: Optional[Decimal] = None
    scope: Optional[DiscountScope] = None
    is_active: Optional[bool] = None
    is_giveaway: Optional[bool] = None
    max_uses: Optional[int] = Field(default=None, ge=1)
    expires_at: Optional[datetime] = None


class DiscountTemplateResponse(BaseModel):
    id: int
    name: str
    description: Optional[str]
    discount_type: DiscountType
    discount_value: Decimal
    scope: DiscountScope
    is_active: bool
    is_giveaway: bool
    max_uses: Optional[int] = None
    expires_at: Optional[datetime] = None
    usage_count: int = 0
    remaining_uses: Optional[int] = None  # None when max_uses is unlimited
    created_at: datetime
    updated_at: datetime


class QuoteDiscountCreate(BaseModel):
    template_id: Optional[int] = None  # Use template or create custom
    discount_type: DiscountType
    discount_value: Decimal
    scope: DiscountScope
    description: Optional[str] = None  # Required if no template_id
    quote_item_id: Optional[int] = None  # Required if scope is PRODUCT


class QuoteDiscountResponse(BaseModel):
    id: int
    quote_id: int
    quote_item_id: Optional[int]
    template_id: Optional[int]
    discount_type: DiscountType
    discount_value: Decimal
    scope: DiscountScope
    discount_amount: Decimal
    description: str
    applied_at: datetime
    applied_by_id: int


class OrderItemResponse(BaseModel):
    id: int
    order_id: int
    quote_item_id: Optional[int] = None
    product_id: Optional[int] = None
    description: str
    quantity: Decimal
    unit_price: Decimal
    line_total: Decimal
    discount_amount: Decimal
    final_line_total: Decimal
    sort_order: int
    is_custom: bool
    line_type: Optional[QuoteItemLineType] = None


class OrderUpdate(BaseModel):
    deposit_paid: Optional[bool] = None
    balance_paid: Optional[bool] = None
    paid_in_full: Optional[bool] = None
    installation_booked: Optional[bool] = None
    installation_completed: Optional[bool] = None
    notes: Optional[str] = None
    travel_time_hours_one_way: Optional[Decimal] = None
    distance_miles_one_way: Optional[Decimal] = None
    use_alternate_delivery_address: Optional[bool] = None
    delivery_address_line1: Optional[str] = None
    delivery_address_line2: Optional[str] = None
    delivery_city: Optional[str] = None
    delivery_county: Optional[str] = None
    delivery_postcode: Optional[str] = None
    delivery_country: Optional[str] = None
    delivery_location_notes: Optional[str] = None
    delivery_what3words: Optional[str] = None
    payment_link_url: Optional[str] = None


class OrderAddonItemCreate(BaseModel):
    """Item for add-on order creation."""
    product_id: Optional[int] = None
    description: str
    quantity: Decimal
    unit_price: Decimal
    discount_amount: Decimal = Decimal("0")
    is_custom: bool = False


class OrderAddonCreate(BaseModel):
    """Create an add-on order directly (no quote)."""
    items: List[OrderAddonItemCreate]
    notes: Optional[str] = None


class AccessSheetResponse(BaseModel):
    """For order page: access sheet status and completed data."""
    access_sheet_url: Optional[str] = None
    completed: bool = False
    completed_at: Optional[datetime] = None
    answers: Optional[dict] = None


class PrizeDrawEntryResponse(BaseModel):
    id: Optional[int] = None
    status: Optional[str] = None
    prize_draw_url: Optional[str] = None
    platforms_claimed: List[str] = []
    submitted_at: Optional[datetime] = None
    entry_month: Optional[str] = None
    rejection_note: Optional[str] = None


class OrderResponse(BaseModel):
    id: int
    quote_id: Optional[int] = None  # Nullable for add-on orders
    customer_id: Optional[int] = None
    customer_name: Optional[str] = None
    lead_type: Optional[LeadType] = None
    lead_source: Optional[LeadSource] = None
    customer_since: Optional[datetime] = None
    order_number: str
    parent_order_id: Optional[int] = None
    addon_sequence: Optional[int] = None
    parent_order_number: Optional[str] = None  # For display in lists/views
    subtotal: Decimal
    discount_total: Decimal
    total_amount: Decimal
    deposit_amount: Decimal
    balance_amount: Decimal
    currency: str
    terms_and_conditions: Optional[str] = None
    specification_sheet: Optional[str] = None
    notes: Optional[str] = None
    created_by_id: int
    created_at: datetime
    deposit_paid: bool = False
    balance_paid: bool = False
    paid_in_full: bool = False
    installation_booked: bool = False
    installation_completed: bool = False
    installation_completed_at: Optional[datetime] = None
    installation_scheduled_at: Optional[datetime] = None
    installation_scheduled_end_at: Optional[datetime] = None
    review_request_customer_sent_at: Optional[datetime] = None
    review_request_customer_channel: Optional[str] = None
    invoice_number: Optional[str] = None
    xero_invoice_id: Optional[str] = None
    travel_time_hours_one_way: Optional[Decimal] = None
    distance_miles_one_way: Optional[Decimal] = None
    fulfillment_method: QuoteFulfillmentMethod = QuoteFulfillmentMethod.DELIVERY
    use_alternate_delivery_address: bool = False
    delivery_address_line1: Optional[str] = None
    delivery_address_line2: Optional[str] = None
    delivery_city: Optional[str] = None
    delivery_county: Optional[str] = None
    delivery_postcode: Optional[str] = None
    delivery_country: Optional[str] = None
    delivery_location_notes: Optional[str] = None
    delivery_what3words: Optional[str] = None
    payment_link_url: Optional[str] = None
    is_ninox_origin: bool = False
    delivery_install_ex_vat: Optional[Decimal] = None
    delivery_install_label: Optional[str] = None
    items: List[OrderItemResponse] = []
    access_sheet: Optional[AccessSheetResponse] = None
    review_hub_url: Optional[str] = None
    is_returning_customer_for_review: bool = False
    prize_draw_entry: Optional[PrizeDrawEntryResponse] = None
    sent_to_production_at: Optional[datetime] = None
    sent_to_production_by_id: Optional[int] = None
    sent_to_production_by_name: Optional[str] = None
    # Add-on orders (populated for parent orders)
    addon_orders: Optional[List["OrderResponse"]] = None
    # Combined totals (populated for parent orders with add-ons)
    combined_subtotal: Optional[Decimal] = None
    combined_discount_total: Optional[Decimal] = None
    combined_total_amount: Optional[Decimal] = None
    combined_deposit_amount: Optional[Decimal] = None
    combined_balance_amount: Optional[Decimal] = None


class OrderListResponse(BaseModel):
    items: List[OrderResponse]
    total: int
    page: int
    page_size: int


class CustomerFileResponse(BaseModel):
    """File anchored to a customer, optionally scoped to a quote and/or order."""
    id: int
    customer_id: int
    quote_id: Optional[int] = None
    order_id: Optional[int] = None
    kind: CustomerFileKind
    original_filename: str
    content_type: str
    size_bytes: int
    secure_url: str
    uploaded_by_id: int
    uploaded_by_name: Optional[str] = None
    created_at: datetime


class AccessSheetContextResponse(BaseModel):
    """Public GET: form context and pre-fill for customer."""
    customer_name: str
    order_number: str
    completed: bool = False
    completed_at: Optional[datetime] = None
    answers: Optional[dict] = None  # If completed, existing answers


class AccessSheetSubmitRequest(BaseModel):
    """Public POST: form submission from customer."""
    access_4x4_trailer: Optional[str] = None  # yes | no
    access_4x4_notes: Optional[str] = None
    drive_near_build: Optional[str] = None
    drive_near_build_notes: Optional[str] = None
    permission_drive_land: Optional[str] = None
    permission_drive_land_notes: Optional[str] = None
    balances_paid_before: Optional[str] = None
    balances_paid_before_notes: Optional[str] = None
    horses_contained: Optional[str] = None
    horses_contained_notes: Optional[str] = None
    site_level: Optional[str] = None
    site_level_notes: Optional[str] = None
    area_clear: Optional[str] = None
    area_clear_notes: Optional[str] = None
    ground_type: Optional[str] = None  # NEW_CONCRETE | OLD_CONCRETE | GRASS_FIELD | HARDCORE
    brickwork_if_concrete: Optional[str] = None
    brickwork_notes: Optional[str] = None
    electricity_available: Optional[str] = None
    electricity_notes: Optional[str] = None
    toilet_facilities: Optional[str] = None
    toilet_notes: Optional[str] = None
    customer_signature: Optional[str] = None
    notes: Optional[str] = None


class AccessSheetSendResponse(BaseModel):
    """Response from POST send: link for staff to copy or email."""
    access_sheet_url: str
    access_token: str


class DiscountRequestCreate(BaseModel):
    discount_type: DiscountType
    discount_value: Decimal
    scope: DiscountScope
    reason: Optional[str] = None


class DiscountRequestResponse(BaseModel):
    id: int
    quote_id: int
    requested_by_id: int
    requested_by_name: Optional[str] = None
    discount_type: DiscountType
    discount_value: Decimal
    scope: DiscountScope
    reason: Optional[str]
    status: DiscountRequestStatus
    approved_by_id: Optional[int]
    responded_at: Optional[datetime]
    rejection_reason: Optional[str]
    created_at: datetime
    updated_at: datetime
    quote_number: Optional[str] = None


class DiscountRequestReject(BaseModel):
    rejection_reason: Optional[str] = None


class OrderSendReviewRequestRequest(BaseModel):
    channel: str = "sms"  # "email" | "sms"
    use_returning_template: Optional[bool] = None  # None = auto when eligible


class OrderSendReviewRequestResponse(BaseModel):
    success: bool
    channel: Optional[str] = None
    staff_reminder_acted: bool = False
    message: Optional[str] = None


class ReminderResponse(BaseModel):
    id: int
    reminder_type: ReminderType
    lead_id: Optional[int]
    quote_id: Optional[int]
    order_id: Optional[int] = None
    order_number: Optional[str] = None
    customer_id: Optional[int]
    assigned_to_id: int
    priority: ReminderPriority
    title: str
    message: str
    suggested_action: SuggestedAction
    days_stale: int
    stale_reference_at: Optional[datetime] = None
    stale_source_label: Optional[str] = None
    created_at: datetime
    dismissed_at: Optional[datetime]
    acted_upon_at: Optional[datetime]
    resolution_notes: Optional[str] = None
    acknowledged_at: Optional[datetime] = None
    lead_name: Optional[str] = None
    quote_number: Optional[str] = None
    customer_name: Optional[str] = None
    due_date: Optional[date] = None
    created_by_id: Optional[int] = None
    created_by_name: Optional[str] = None
    assigned_to_name: Optional[str] = None
    # Latest customer auto-outreach (SMS/email) for this reminder's lead or quote
    auto_outreach_status: Optional[str] = None
    auto_outreach_channel: Optional[str] = None
    auto_outreach_sent_at: Optional[datetime] = None
    auto_outreach_failure_reason: Optional[str] = None
    auto_outreach_rule_name: Optional[str] = None
    review_request_customer_sent_at: Optional[datetime] = None
    review_request_customer_channel: Optional[str] = None


class UserTaskCreate(BaseModel):
    title: str
    message: str
    due_date: date
    assigned_to_id: Optional[int] = None  # Defaults to current user
    customer_id: Optional[int] = None


class ManualReminderCreate(BaseModel):
    """Create a user-defined reminder (e.g. call back)."""
    customer_id: int
    title: str
    message: str
    reminder_date: date  # Day to be reminded


class ReminderDismissRequest(BaseModel):
    reason: Optional[str] = None


class ReminderActRequest(BaseModel):
    action_taken: str
    notes: Optional[str] = None


class AutomatedReminderCleanupRequest(BaseModel):
    priority: Optional[ReminderPriority] = None
    reminder_type: Optional[ReminderType] = None
    assigned_to_me: Optional[bool] = None


class AutomatedReminderCleanupResponse(BaseModel):
    deleted_count: int
    deleted_ids: List[int]


class ReminderRuleResponse(BaseModel):
    id: int
    rule_name: str
    entity_type: str
    status: Optional[str]
    threshold_minutes: int
    check_type: str
    is_active: bool
    priority: ReminderPriority
    suggested_action: SuggestedAction
    created_at: datetime
    updated_at: datetime
    customer_outreach_channel: Optional[str] = None
    customer_outreach_sms_template_id: Optional[int] = None
    customer_outreach_email_template_id: Optional[int] = None
    customer_outreach_cooldown_days: int = 14
    customer_outreach_on_lead_create: bool = False


class ReminderRuleUpdate(BaseModel):
    threshold_minutes: Optional[int] = None
    is_active: Optional[bool] = None
    priority: Optional[ReminderPriority] = None
    suggested_action: Optional[SuggestedAction] = None
    customer_outreach_channel: Optional[str] = None
    customer_outreach_sms_template_id: Optional[int] = None
    customer_outreach_email_template_id: Optional[int] = None
    customer_outreach_cooldown_days: Optional[int] = None
    customer_outreach_on_lead_create: Optional[bool] = None


class ReminderRuleCreate(BaseModel):
    rule_name: str
    entity_type: str  # LEAD | QUOTE
    status: Optional[str] = None
    threshold_minutes: int = 0
    check_type: str
    is_active: bool = True
    priority: ReminderPriority = ReminderPriority.MEDIUM
    suggested_action: SuggestedAction
    customer_outreach_channel: Optional[str] = None
    customer_outreach_sms_template_id: Optional[int] = None
    customer_outreach_email_template_id: Optional[int] = None
    customer_outreach_cooldown_days: Optional[int] = 14
    customer_outreach_on_lead_create: Optional[bool] = False


class OutreachSendTargetType(str, Enum):
    LEAD = "LEAD"
    QUOTE = "QUOTE"


class OutreachSendListItemResponse(BaseModel):
    id: int
    reminder_rule_id: int
    reminder_rule_name: str
    customer_id: int
    customer_name: Optional[str] = None
    channel: str
    target_type: OutreachSendTargetType
    lead_id: Optional[int] = None
    lead_name: Optional[str] = None
    quote_id: Optional[int] = None
    quote_number: Optional[str] = None
    external_message_id: Optional[str] = None
    status: str = "SENT"
    failure_reason: Optional[str] = None
    sent_at: datetime


class OutreachSendListResponse(BaseModel):
    items: List[OutreachSendListItemResponse]
    total: int
    page: int
    page_size: int


class StaleSummaryResponse(BaseModel):
    total_reminders: int
    urgent_count: int
    high_count: int
    medium_count: int
    low_count: int
    stale_leads_count: int
    stale_quotes_count: int


class WeeklyPlanRunResponse(BaseModel):
    id: int
    week_start: date
    generated_at: datetime
    scope: WeeklyPlanScope
    model_version: str
    generated_by_id: Optional[int] = None
    total_items: int
    auto_eligible_items: int
    auto_sent_items: int


class WeeklyPlanItemResponse(BaseModel):
    id: int
    plan_run_id: int
    lead_id: Optional[int] = None
    quote_id: Optional[int] = None
    customer_id: Optional[int] = None
    assigned_to_id: Optional[int] = None
    assigned_to_name: Optional[str] = None
    customer_name: Optional[str] = None
    customer_email: Optional[str] = None
    customer_phone: Optional[str] = None
    customer_sms_bot_stopped: bool = False
    customer_automated_outreach_opt_out: bool = False
    quote_number: Optional[str] = None
    lead_name: Optional[str] = None
    priority_score: Decimal
    confidence: Decimal
    order_likelihood_score: Decimal
    order_likelihood_confidence: Decimal
    order_likelihood_reasons: List[str] = []
    likelihood_explanation: Optional[str] = None
    recommended_next_steps: List[str] = []
    reason_codes: List[str] = []
    recommended_action: SuggestedAction
    channel: Optional[str] = None
    status: WeeklyPlanItemStatus
    auto_eligible: bool
    suggested_message: Optional[str] = None
    due_date: Optional[date] = None
    days_stale: Optional[int] = None
    stale_reference_at: Optional[datetime] = None
    stale_source_label: Optional[str] = None
    executed_at: Optional[datetime] = None
    execution_error: Optional[str] = None
    outcome_result: Optional[str] = None
    response_received: bool = False
    created_at: datetime
    updated_at: datetime


class WeeklyPlanItemOutcomeUpdate(BaseModel):
    status: Optional[WeeklyPlanItemStatus] = None
    outcome_result: Optional[str] = None
    response_received: Optional[bool] = None
    suggested_message: Optional[str] = None


class WeeklyPlanListResponse(BaseModel):
    run: WeeklyPlanRunResponse
    items: List[WeeklyPlanItemResponse]


class WeeklyPlanTemplateCreate(BaseModel):
    name: str
    description: Optional[str] = None
    suggested_action: SuggestedAction
    channel: str
    subject_template: Optional[str] = None
    body_template: str
    is_active: Optional[bool] = True


class WeeklyPlanTemplateUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    suggested_action: Optional[SuggestedAction] = None
    channel: Optional[str] = None
    subject_template: Optional[str] = None
    body_template: Optional[str] = None
    is_active: Optional[bool] = None


class WeeklyPlanTemplateResponse(BaseModel):
    id: int
    name: str
    description: Optional[str] = None
    suggested_action: SuggestedAction
    channel: str
    subject_template: Optional[str] = None
    body_template: str
    is_active: bool
    created_by_id: int
    created_at: datetime
    updated_at: datetime
    created_by_name: Optional[str] = None


class WeeklyPlanTemplatePreviewRequest(BaseModel):
    customer_name: Optional[str] = None
    quote_number: Optional[str] = None


class WeeklyPlanTemplatePreviewResponse(BaseModel):
    subject: Optional[str] = None
    body: str


class WeeklyPlanBulkSendRequest(BaseModel):
    item_ids: List[int]


class CustomerHistoryEventType(str, Enum):
    ACTIVITY = "ACTIVITY"
    LEAD_STATUS_CHANGE = "LEAD_STATUS_CHANGE"
    QUOTE_CREATED = "QUOTE_CREATED"
    QUOTE_SENT = "QUOTE_SENT"
    QUOTE_VIEWED = "QUOTE_VIEWED"
    QUOTE_ACCEPTED = "QUOTE_ACCEPTED"
    QUOTE_REJECTED = "QUOTE_REJECTED"
    QUOTE_EXPIRED = "QUOTE_EXPIRED"
    QUOTE_UPDATED = "QUOTE_UPDATED"
    QUOTE_PAYMENT_LINK_SENT = "QUOTE_PAYMENT_LINK_SENT"
    EMAIL_SENT = "EMAIL_SENT"
    EMAIL_RECEIVED = "EMAIL_RECEIVED"
    CUSTOMER_CREATED = "CUSTOMER_CREATED"
    CUSTOMER_UPDATED = "CUSTOMER_UPDATED"
    LEAD_QUALIFIED = "LEAD_QUALIFIED"
    OPPORTUNITY_CREATED = "OPPORTUNITY_CREATED"
    ORDER_CREATED = "ORDER_CREATED"
    ORDER_REMOVED = "ORDER_REMOVED"
    ORDER_PAYMENT_UPDATED = "ORDER_PAYMENT_UPDATED"
    ORDER_INSTALLATION_UPDATED = "ORDER_INSTALLATION_UPDATED"
    ORDER_ACCESS_SHEET_SENT = "ORDER_ACCESS_SHEET_SENT"
    ORDER_ACCESS_SHEET_COMPLETED = "ORDER_ACCESS_SHEET_COMPLETED"
    ORDER_ACCESS_SHEET_UNDONE = "ORDER_ACCESS_SHEET_UNDONE"
    ORDER_SENT_TO_PRODUCTION = "ORDER_SENT_TO_PRODUCTION"
    ORDER_XERO_PUSHED = "ORDER_XERO_PUSHED"
    ORDER_PAYMENT_LINK_SENT = "ORDER_PAYMENT_LINK_SENT"
    ORDER_INVOICE_ACTION = "ORDER_INVOICE_ACTION"
    ORDER_REVIEW_REQUEST_SENT = "ORDER_REVIEW_REQUEST_SENT"
    REVIEW_PRIZE_DRAW_SUBMITTED = "REVIEW_PRIZE_DRAW_SUBMITTED"
    REVIEW_PRIZE_DRAW_APPROVED = "REVIEW_PRIZE_DRAW_APPROVED"
    REVIEW_PRIZE_DRAW_REJECTED = "REVIEW_PRIZE_DRAW_REJECTED"
    REVIEW_PRIZE_DRAW_WINNER = "REVIEW_PRIZE_DRAW_WINNER"
    REVIEW_PRIZE_DRAW_WINNER_RESET = "REVIEW_PRIZE_DRAW_WINNER_RESET"
    REVIEW_PRIZE_DRAW_CONGRATULATIONS_SENT = "REVIEW_PRIZE_DRAW_CONGRATULATIONS_SENT"


class ReviewPrizeDrawEntryListItem(BaseModel):
    id: int
    order_id: Optional[int] = None
    order_number: str = ""
    customer_id: Optional[int] = None
    customer_name: str
    platforms_claimed: List[str]
    status: str
    submitted_at: Optional[datetime] = None
    entry_month: Optional[str] = None
    rejection_note: Optional[str] = None
    reviewed_at: Optional[datetime] = None
    reviewed_by_name: Optional[str] = None
    is_manual: bool = False


class ReviewPrizeDrawEntriesResponse(BaseModel):
    entries: List[ReviewPrizeDrawEntryListItem]
    approved_count: int = 0


class ReviewPrizeDrawRejectRequest(BaseModel):
    note: Optional[str] = None


class ReviewPrizeDrawAddManualRequest(BaseModel):
    month: str
    names: List[str]


class ReviewPrizeDrawPickWinnerRequest(BaseModel):
    month: str


class ReviewPrizeDrawResetWinnerResponse(BaseModel):
    success: bool
    month: str


class ReviewPrizeDrawDeleteEntryResponse(BaseModel):
    success: bool


class ReviewPrizeDrawSendCongratulationsRequest(BaseModel):
    month: str
    channel: str = "sms"  # "email" | "sms"
    force: bool = False


class ReviewPrizeDrawWinnerResponse(BaseModel):
    month: str
    entry_id: int
    order_id: Optional[int] = None
    order_number: str = ""
    customer_id: Optional[int] = None
    customer_name: str
    platforms_claimed: List[str]
    is_manual: bool = False
    picked_at: datetime
    picked_by_id: int
    picked_by_name: Optional[str] = None
    congratulations_sent_at: Optional[datetime] = None
    congratulations_channel: Optional[str] = None
    congratulations_sent_by_name: Optional[str] = None


class ReviewPrizePublicPlatform(BaseModel):
    code: str
    label: str


class ReviewPrizePublicContextResponse(BaseModel):
    customer_name: str
    order_number: str
    prize_title: Optional[str] = None
    prize_terms: Optional[str] = None
    min_platforms: int = 2
    platforms: List[ReviewPrizePublicPlatform] = []
    status: Optional[str] = None
    platforms_claimed: List[str] = []
    submitted_at: Optional[datetime] = None
    can_submit: bool = True


class ReviewPrizePublicSubmitRequest(BaseModel):
    platforms: List[str]


class ReviewHubPublicPlatform(BaseModel):
    code: str
    label: str
    url: str


class ReviewHubPrizeDrawBlock(BaseModel):
    title: str
    terms: Optional[str] = None
    min_platforms: int = 2
    url: str


class ReviewHubPublicContextResponse(BaseModel):
    company_name: str
    customer_name: Optional[str] = None
    order_number: str
    platforms: List[ReviewHubPublicPlatform] = []
    prize_draw: Optional[ReviewHubPrizeDrawBlock] = None


class OrderSendPaymentLinkRequest(BaseModel):
    channel: str = "sms"  # "email" | "sms"
    payment_url: Optional[str] = None
    to_email: Optional[str] = None
    to_phone: Optional[str] = None
    subject: Optional[str] = None
    body: Optional[str] = None
    template_id: Optional[int] = None
    save_link_on_order: bool = False


class OrderSendPaymentLinkResponse(BaseModel):
    message: str
    channel: str


class QuoteSendPaymentLinkRequest(BaseModel):
    channel: str = "sms"  # "email" | "sms"
    payment_url: Optional[str] = None
    to_email: Optional[str] = None
    to_phone: Optional[str] = None
    subject: Optional[str] = None
    body: Optional[str] = None
    template_id: Optional[int] = None
    save_link_on_quote: bool = False


class QuoteSendPaymentLinkResponse(BaseModel):
    message: str
    channel: str


class CustomerHistoryEvent(BaseModel):
    event_type: CustomerHistoryEventType
    timestamp: datetime
    title: str
    description: Optional[str] = None
    metadata: Optional[dict] = None  # Additional context (quote number, lead status, etc.)
    created_by_name: Optional[str] = None
    created_by_id: Optional[int] = None


class CustomerHistoryResponse(BaseModel):
    events: List[CustomerHistoryEvent]


class DealerWelcomeResponse(BaseModel):
    dealer_id: int
    dealer_name: str
    user_id: int
    user_name: str
    commission_pct: int


class DealerQuoteProductItem(BaseModel):
    product_id: int
    quantity: Decimal = Decimal("1")
    selected_extra_ids: List[int] = Field(default_factory=list)


class DealerDeliveryEstimateInclusion(str, Enum):
    NONE = "none"
    DELIVERY_ONLY = "delivery_only"
    DELIVERY_AND_INSTALL = "delivery_and_install"
    COLLECTION = "collection"


class DealerQuoteCreate(BaseModel):
    customer_name: str
    customer_email: Optional[str] = None
    customer_phone: Optional[str] = None
    customer_address: Optional[str] = None
    customer_postcode: Optional[str] = None
    delivery_estimate_inclusion: DealerDeliveryEstimateInclusion = DealerDeliveryEstimateInclusion.NONE
    fulfillment_method: QuoteFulfillmentMethod = QuoteFulfillmentMethod.DELIVERY
    notes: Optional[str] = None
    valid_until: Optional[datetime] = None
    product_items: List[DealerQuoteProductItem]
    discount_template_ids: List[int] = Field(default_factory=list)


class DealerConfiguratorDraftCreate(BaseModel):
    """Create an empty dealer draft quote for the dealer configurator flow."""

    customer_name: str
    customer_email: Optional[str] = None
    customer_phone: Optional[str] = None
    customer_address: Optional[str] = None
    customer_postcode: Optional[str] = None
    notes: Optional[str] = None
    valid_until: Optional[datetime] = None


class DealerConfiguratorApply(BaseModel):
    """Optional dealer discounts to apply when converting a configurator layout to quote lines."""

    discount_template_ids: List[int] = Field(default_factory=list)


class DealerAllowedDiscountPolicyResponse(BaseModel):
    mode: DealerDiscountMode
    allow_fixed_amount: bool
    allow_percentage: bool
    max_discount_percentage: Optional[Decimal] = None
    max_discount_amount: Optional[Decimal] = None
    allowed_discount_template_ids: List[int] = Field(default_factory=list)


class DealerSummaryResponse(BaseModel):
    id: int
    name: str
    company_name: Optional[str] = None
    is_active: bool


class DealerDiscountPolicyAdminUpdate(BaseModel):
    mode: DealerDiscountMode = DealerDiscountMode.TEMPLATE
    allow_fixed_amount: bool = False
    allow_percentage: bool = False
    max_discount_percentage: Optional[Decimal] = None
    max_discount_amount: Optional[Decimal] = None
    allowed_discount_template_ids: List[int] = Field(default_factory=list)


class DealerDiscountPolicyAdminResponse(BaseModel):
    dealer_id: int
    mode: DealerDiscountMode
    allow_fixed_amount: bool
    allow_percentage: bool
    max_discount_percentage: Optional[Decimal] = None
    max_discount_amount: Optional[Decimal] = None
    allowed_discount_template_ids: List[int] = Field(default_factory=list)


class DealerProfileResponse(BaseModel):
    id: int
    name: str
    company_name: Optional[str] = None
    contact_name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    vat_number: Optional[str] = None
    registration_number: Optional[str] = None
    website: Optional[str] = None
    logo_url: Optional[str] = None
    is_active: bool


class DealerProfileUpdate(BaseModel):
    name: Optional[str] = None
    company_name: Optional[str] = None
    contact_name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    vat_number: Optional[str] = None
    registration_number: Optional[str] = None
    website: Optional[str] = None


ConfiguratorCatalogResponse.model_rebuild()
ProductResponse.model_rebuild()
