from sqlmodel import SQLModel, create_engine, Session, text as sql_text
from sqlalchemy import event, inspect, text
from typing import Generator
import os
from dotenv import load_dotenv

load_dotenv()


def _resolve_database_url() -> str:
    """
    Railway private URL (postgres.railway.internal) only works when API and Postgres
    are in the same project with private networking. If that times out, set on the API service:
      DATABASE_USE_PUBLIC=true
      DATABASE_PUBLIC_URL=<reference Postgres DATABASE_PUBLIC_URL>
    """
    use_public = os.getenv("DATABASE_USE_PUBLIC", "").strip().lower() in ("1", "true", "yes")
    public_url = os.getenv("DATABASE_PUBLIC_URL", "").strip()
    if use_public and public_url:
        return public_url
    return os.getenv("DATABASE_URL", "postgresql://user:password@localhost:5432/leadlock").strip()


def _normalize_database_url(url: str) -> str:
    """
    Normalize a database URL for SQLAlchemy without mutating os.environ.

    Railway and some providers use postgres://; SQLAlchemy expects postgresql://.
    SQLAlchemy 2.1+ defaults bare postgresql:// to psycopg (v3). Keep psycopg2
    so installs that only ship psycopg2-binary continue to start.
    """
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg2://" + url[len("postgresql://") :]
    # Railway Postgres requires SSL for public proxy URLs; private *.railway.internal often works without it.
    is_railway_internal = ".railway.internal" in url
    if (
        "localhost" not in url
        and "127.0.0.1" not in url
        and not is_railway_internal
        and not url.startswith("sqlite")
    ):
        if "sslmode=" not in url and "?" not in url:
            url = url + "?sslmode=require"
        elif "sslmode=" not in url and "?" in url:
            url = url + "&sslmode=require"
    return url


DATABASE_URL = _normalize_database_url(_resolve_database_url())

_engine_kwargs: dict = {"echo": False, "pool_pre_ping": True}
if not DATABASE_URL.startswith("sqlite"):
    _engine_kwargs.update(
        {
            "pool_size": int(os.getenv("DB_POOL_SIZE", "10")),
            "max_overflow": int(os.getenv("DB_MAX_OVERFLOW", "10")),
            "pool_timeout": int(os.getenv("DB_POOL_TIMEOUT", "30")),
            "connect_args": {
                "connect_timeout": int(os.getenv("DB_CONNECT_TIMEOUT", "10")),
            },
        }
    )
engine = create_engine(DATABASE_URL, **_engine_kwargs)


def _migration_mode_enabled() -> bool:
    return os.getenv("LEADLOCK_MIGRATION_MODE", "").strip().lower() in ("1", "true", "yes", "on")


@event.listens_for(engine, "connect")
def _configure_db_connection(dbapi_connection, _connection_record) -> None:
    """Worker migrations only: avoid Railway/session statement_timeout aborting DDL."""
    if not _migration_mode_enabled() or engine.dialect.name != "postgresql":
        return
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("SET statement_timeout = 0")
        cursor.execute("SET lock_timeout = 120000")
    finally:
        cursor.close()


def _ensure_facebook_advert_schema(engine) -> None:
    """
    Ensure facebookadvertprofile exists and lead.facebook_advert_profile_id is present.
    Must run even if later migration steps error out (those errors abort the big migration try
    and previously skipped this step, leaving ORM ↔ DB mismatch and 500s on /api/leads, /api/quotes).
    """
    import sys

    try:
        insp = inspect(engine)
        if not insp.has_table("lead"):
            return

        is_pg = getattr(engine.dialect, "name", "") == "postgresql"

        if is_pg:
            try:
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            """
                            CREATE TABLE IF NOT EXISTS facebookadvertprofile (
                                id SERIAL PRIMARY KEY,
                                name VARCHAR(255) NOT NULL,
                                offer_type VARCHAR(255),
                                image_url TEXT,
                                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                            )
                            """
                        )
                    )
                    conn.execute(
                        text(
                            "CREATE INDEX IF NOT EXISTS ix_facebookadvertprofile_is_active ON facebookadvertprofile (is_active)"
                        )
                    )
            except Exception as e:
                err = str(e).lower()
                if "already exists" not in err and "duplicate" not in err:
                    print(f"[facebook_advert] Error ensuring facebookadvertprofile: {e}", file=sys.stderr, flush=True)

        try:
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "ALTER TABLE lead ADD COLUMN IF NOT EXISTS facebook_advert_profile_id INTEGER"
                    )
                )
            print("[facebook_advert] Ensured lead.facebook_advert_profile_id column", file=sys.stderr, flush=True)
        except Exception as e:
            err = str(e).lower()
            if "already exists" not in err and "duplicate" not in err:
                print(f"[facebook_advert] Error adding lead.facebook_advert_profile_id: {e}", file=sys.stderr, flush=True)

        if is_pg:
            try:
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            """
                            DO $fbadvertfk$
                            BEGIN
                                IF NOT EXISTS (
                                    SELECT 1 FROM pg_constraint WHERE conname = 'fk_lead_facebook_advert_profile'
                                ) THEN
                                    ALTER TABLE lead ADD CONSTRAINT fk_lead_facebook_advert_profile
                                    FOREIGN KEY (facebook_advert_profile_id) REFERENCES facebookadvertprofile(id)
                                    ON DELETE SET NULL;
                                END IF;
                            END
                            $fbadvertfk$;
                            """
                        )
                    )
                print("[facebook_advert] Ensured fk_lead_facebook_advert_profile", file=sys.stderr, flush=True)
            except Exception as e:
                err = str(e).lower()
                if "already exists" not in err and "duplicate" not in err:
                    print(f"[facebook_advert] Error adding FK fk_lead_facebook_advert_profile: {e}", file=sys.stderr, flush=True)

        try:
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS ix_lead_facebook_advert_profile_id ON lead (facebook_advert_profile_id)"
                    )
                )
        except Exception as e:
            err = str(e).lower()
            if "already exists" not in err and "duplicate" not in err:
                print(f"[facebook_advert] Error adding ix_lead_facebook_advert_profile_id: {e}", file=sys.stderr, flush=True)
    except Exception as e:
        print(f"[facebook_advert] Schema ensure failed: {e}", file=sys.stderr, flush=True)
        import traceback

        print(traceback.format_exc(), file=sys.stderr, flush=True)


def _ensure_archive_columns(engine) -> None:
    """Add archived_at to lead and quote for existing databases."""
    import sys

    try:
        insp = inspect(engine)
        if insp.has_table("lead"):
            cols = [c["name"] for c in insp.get_columns("lead")]
            if "archived_at" not in cols:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TABLE lead ADD COLUMN archived_at TIMESTAMP"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_lead_archived_at ON lead (archived_at)"))
                print("Added archived_at to lead table", file=sys.stderr, flush=True)
        if insp.has_table("quote"):
            cols = [c["name"] for c in insp.get_columns("quote")]
            if "archived_at" not in cols:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TABLE quote ADD COLUMN archived_at TIMESTAMP"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_quote_archived_at ON quote (archived_at)"))
                print("Added archived_at to quote table", file=sys.stderr, flush=True)
    except Exception as e:
        print(f"Warning: could not ensure archive columns: {e}", file=sys.stderr, flush=True)


def _ensure_quote_payment_link_url_column(engine) -> None:
    """Add payment_link_url to quote before the main migration block (runs on API + worker startup)."""
    import sys

    try:
        insp = inspect(engine)
        if not insp.has_table("quote"):
            return
        cols = [c["name"] for c in insp.get_columns("quote")]
        if "payment_link_url" in cols:
            return
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE quote ADD COLUMN payment_link_url VARCHAR(2048)"))
        print("Added payment_link_url to quote table", file=sys.stderr, flush=True)
    except Exception as e:
        err = str(e).lower()
        if "already exists" not in err and "duplicate" not in err:
            print(f"Warning: could not ensure quote.payment_link_url: {e}", file=sys.stderr, flush=True)


def _ensure_default_payment_link_url_column(engine) -> None:
    """Add company default PayPal/pay-by-link URL and seed it when missing."""
    import sys
    from app.payment_link_service import DEFAULT_PAYPAL_PAYMENT_LINK

    try:
        insp = inspect(engine)
        if not insp.has_table("companysettings"):
            return
        cols = [c["name"] for c in insp.get_columns("companysettings")]
        if "default_payment_link_url" not in cols:
            with engine.begin() as conn:
                conn.execute(
                    text("ALTER TABLE companysettings ADD COLUMN default_payment_link_url VARCHAR(2048)")
                )
            print("Added default_payment_link_url to companysettings", file=sys.stderr, flush=True)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE companysettings SET default_payment_link_url = :url "
                    "WHERE default_payment_link_url IS NULL OR TRIM(default_payment_link_url) = ''"
                ),
                {"url": DEFAULT_PAYPAL_PAYMENT_LINK},
            )
    except Exception as e:
        err = str(e).lower()
        if "already exists" not in err and "duplicate" not in err:
            print(
                f"Warning: could not ensure companysettings.default_payment_link_url: {e}",
                file=sys.stderr,
                flush=True,
            )


def _ensure_quote_on_hold_at_column(engine) -> None:
    """Add on_hold_at to quote (customer SMS HOLD keyword)."""
    import sys

    try:
        insp = inspect(engine)
        if not insp.has_table("quote"):
            return
        cols = [c["name"] for c in insp.get_columns("quote")]
        if "on_hold_at" in cols:
            return
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE quote ADD COLUMN on_hold_at TIMESTAMP"))
        print("Added on_hold_at to quote table", file=sys.stderr, flush=True)
    except Exception as e:
        err = str(e).lower()
        if "already exists" not in err and "duplicate" not in err:
            print(f"Warning: could not ensure quote.on_hold_at: {e}", file=sys.stderr, flush=True)


def _ensure_quote_rejected_by_id_column(engine) -> None:
    """Add rejected_by_id to quote (staff/system who closed or lost the quote)."""
    import sys

    try:
        insp = inspect(engine)
        if not insp.has_table("quote"):
            return
        cols = [c["name"] for c in insp.get_columns("quote")]
        if "rejected_by_id" in cols:
            return
        with engine.begin() as conn:
            conn.execute(text('ALTER TABLE quote ADD COLUMN rejected_by_id INTEGER REFERENCES "user"(id)'))
        print("Added rejected_by_id to quote table", file=sys.stderr, flush=True)
    except Exception as e:
        err = str(e).lower()
        if "already exists" not in err and "duplicate" not in err:
            print(f"Warning: could not ensure quote.rejected_by_id: {e}", file=sys.stderr, flush=True)


def _ensure_orderitem_line_type_column(engine) -> None:
    """Add line_type to orderitem (DELIVERY / INSTALLATION snapshot from quote)."""
    import sys

    try:
        insp = inspect(engine)
        if not insp.has_table("orderitem"):
            return
        cols = [c["name"] for c in insp.get_columns("orderitem")]
        added = False
        if "line_type" not in cols:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE orderitem ADD COLUMN line_type VARCHAR"))
            added = True
        # Best-effort backfill from linked quote items (dialect-specific)
        dialect = getattr(engine.dialect, "name", "")
        with engine.begin() as conn:
            if dialect == "postgresql":
                conn.execute(
                    text(
                        """
                        UPDATE orderitem AS oi
                        SET line_type = qi.line_type
                        FROM quoteitem AS qi
                        WHERE oi.quote_item_id = qi.id
                          AND qi.line_type IS NOT NULL
                          AND oi.line_type IS NULL
                        """
                    )
                )
            else:
                conn.execute(
                    text(
                        """
                        UPDATE orderitem
                        SET line_type = (
                            SELECT qi.line_type FROM quoteitem AS qi
                            WHERE qi.id = orderitem.quote_item_id
                        )
                        WHERE quote_item_id IS NOT NULL
                          AND line_type IS NULL
                          AND EXISTS (
                            SELECT 1 FROM quoteitem AS qi
                            WHERE qi.id = orderitem.quote_item_id
                              AND qi.line_type IS NOT NULL
                          )
                        """
                    )
                )
        if added:
            print("Added line_type to orderitem table", file=sys.stderr, flush=True)
    except Exception as e:
        err = str(e).lower()
        if "already exists" not in err and "duplicate" not in err:
            print(f"Warning: could not ensure orderitem.line_type: {e}", file=sys.stderr, flush=True)


def _ensure_list_performance_indexes(engine) -> None:
    """Indexes for customer list ordering and unread-count aggregations (Railway public DB latency)."""
    import sys

    if getattr(engine.dialect, "name", "") != "postgresql":
        return
    statements = [
        'CREATE INDEX IF NOT EXISTS ix_user_email_lower ON "user" (lower(email))',
        "CREATE INDEX IF NOT EXISTS ix_customer_created_at ON customer (created_at DESC)",
        (
            "CREATE INDEX IF NOT EXISTS ix_smsmessage_customer_unread "
            "ON smsmessage (customer_id) WHERE read_at IS NULL"
        ),
        (
            "CREATE INDEX IF NOT EXISTS ix_messengermessage_customer_unread "
            "ON messengermessage (customer_id) WHERE read_at IS NULL"
        ),
        (
            "CREATE INDEX IF NOT EXISTS ix_email_customer_unread "
            "ON email (customer_id) WHERE read_at IS NULL"
        ),
        (
            "CREATE INDEX IF NOT EXISTS ix_smsmessage_unread_received "
            "ON smsmessage (customer_id, created_at DESC) "
            "WHERE direction = 'RECEIVED' AND read_at IS NULL"
        ),
        (
            "CREATE INDEX IF NOT EXISTS ix_messengermessage_unread_received "
            "ON messengermessage (customer_id, created_at DESC) "
            "WHERE direction = 'RECEIVED' AND read_at IS NULL"
        ),
        (
            "CREATE INDEX IF NOT EXISTS ix_email_unread_received "
            "ON email (customer_id, created_at DESC) "
            "WHERE direction = 'RECEIVED' AND read_at IS NULL"
        ),
        (
            "CREATE INDEX IF NOT EXISTS ix_lead_customer_status "
            "ON lead (customer_id, status) WHERE customer_id IS NOT NULL"
        ),
        (
            "CREATE INDEX IF NOT EXISTS ix_lead_active_created "
            "ON lead (created_at DESC) WHERE archived_at IS NULL"
        ),
    ]
    try:
        with engine.begin() as conn:
            for stmt in statements:
                conn.execute(text(stmt))
        print("List/unread performance indexes ensured", file=sys.stderr, flush=True)
    except Exception as e:
        print(f"Warning: list performance indexes skipped: {e}", file=sys.stderr, flush=True)


def _ensure_dealer_portal_schema(engine) -> None:
    """Add dealer portal tables/columns for strict isolation."""
    import sys

    try:
        inspector = inspect(engine)
        if not inspector.has_table("user"):
            return

        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS dealer (
                        id SERIAL PRIMARY KEY,
                        name VARCHAR(255) NOT NULL UNIQUE,
                        company_name VARCHAR(255),
                        contact_name VARCHAR(255),
                        email VARCHAR(255),
                        phone VARCHAR(255),
                        address TEXT,
                        vat_number VARCHAR(255),
                        registration_number VARCHAR(255),
                        website VARCHAR(2048),
                        logo_url VARCHAR(2048),
                        is_active BOOLEAN NOT NULL DEFAULT TRUE,
                        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
            )
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_dealer_name ON dealer (name)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_dealer_email ON dealer (email)"))
            conn.execute(text("ALTER TABLE dealer ADD COLUMN IF NOT EXISTS company_name VARCHAR(255)"))
            conn.execute(text("ALTER TABLE dealer ADD COLUMN IF NOT EXISTS contact_name VARCHAR(255)"))
            conn.execute(text("ALTER TABLE dealer ADD COLUMN IF NOT EXISTS email VARCHAR(255)"))
            conn.execute(text("ALTER TABLE dealer ADD COLUMN IF NOT EXISTS phone VARCHAR(255)"))
            conn.execute(text("ALTER TABLE dealer ADD COLUMN IF NOT EXISTS address TEXT"))
            conn.execute(text("ALTER TABLE dealer ADD COLUMN IF NOT EXISTS vat_number VARCHAR(255)"))
            conn.execute(text("ALTER TABLE dealer ADD COLUMN IF NOT EXISTS registration_number VARCHAR(255)"))
            conn.execute(text("ALTER TABLE dealer ADD COLUMN IF NOT EXISTS website VARCHAR(2048)"))
            conn.execute(text("ALTER TABLE dealer ADD COLUMN IF NOT EXISTS logo_url VARCHAR(2048)"))

            conn.execute(text('ALTER TABLE "user" ADD COLUMN IF NOT EXISTS dealer_id INTEGER REFERENCES dealer(id)'))
            conn.execute(text('ALTER TABLE "user" ADD COLUMN IF NOT EXISTS dealer_commission_pct INTEGER'))
            conn.execute(text('CREATE INDEX IF NOT EXISTS ix_user_dealer_id ON "user" (dealer_id)'))
            conn.execute(
                text(
                    'ALTER TABLE "user" DROP CONSTRAINT IF EXISTS ck_user_dealer_commission_pct'
                )
            )
            conn.execute(
                text(
                    """
                    ALTER TABLE "user"
                    ADD CONSTRAINT ck_user_dealer_commission_pct
                    CHECK (
                        dealer_commission_pct IS NULL
                        OR dealer_commission_pct IN (10, 15)
                    )
                    """
                )
            )

            if inspector.has_table("quote"):
                conn.execute(text("ALTER TABLE quote ADD COLUMN IF NOT EXISTS dealer_id INTEGER REFERENCES dealer(id)"))
                conn.execute(text("ALTER TABLE quote ADD COLUMN IF NOT EXISTS dealer_customer_name VARCHAR(255)"))
                conn.execute(text("ALTER TABLE quote ADD COLUMN IF NOT EXISTS dealer_customer_email VARCHAR(255)"))
                conn.execute(text("ALTER TABLE quote ADD COLUMN IF NOT EXISTS dealer_customer_phone VARCHAR(255)"))
                conn.execute(text("ALTER TABLE quote ADD COLUMN IF NOT EXISTS dealer_customer_address TEXT"))
                conn.execute(
                    text("ALTER TABLE quote ADD COLUMN IF NOT EXISTS dealer_customer_postcode VARCHAR(16)")
                )
                conn.execute(text("ALTER TABLE quote ADD COLUMN IF NOT EXISTS revision_hash VARCHAR(128)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_quote_dealer_id ON quote (dealer_id)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_quote_revision_hash ON quote (revision_hash)"))

            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS dealerproductaccess (
                        id SERIAL PRIMARY KEY,
                        dealer_id INTEGER NOT NULL REFERENCES dealer(id),
                        product_id INTEGER NOT NULL REFERENCES product(id),
                        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        CONSTRAINT uq_dealer_product_access UNIQUE (dealer_id, product_id)
                    )
                    """
                )
            )
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_dealerproductaccess_dealer_id ON dealerproductaccess (dealer_id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_dealerproductaccess_product_id ON dealerproductaccess (product_id)"))

            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS dealeralloweddiscount (
                        id SERIAL PRIMARY KEY,
                        dealer_id INTEGER NOT NULL REFERENCES dealer(id),
                        discount_template_id INTEGER NOT NULL REFERENCES discounttemplate(id),
                        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        CONSTRAINT uq_dealer_allowed_discount_template UNIQUE (dealer_id, discount_template_id)
                    )
                    """
                )
            )
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_dealeralloweddiscount_dealer_id ON dealeralloweddiscount (dealer_id)"))

            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS dealerdiscountpolicy (
                        id SERIAL PRIMARY KEY,
                        dealer_id INTEGER NOT NULL UNIQUE REFERENCES dealer(id),
                        mode VARCHAR(20) NOT NULL DEFAULT 'TEMPLATE',
                        allow_fixed_amount BOOLEAN NOT NULL DEFAULT FALSE,
                        allow_percentage BOOLEAN NOT NULL DEFAULT FALSE,
                        max_discount_percentage NUMERIC(10, 2),
                        max_discount_amount NUMERIC(10, 2),
                        updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
            )

        print("Dealer portal schema ensured", file=sys.stderr, flush=True)
    except Exception as e:
        print(f"Warning: could not ensure dealer schema: {e}", file=sys.stderr, flush=True)


def _ensure_weekly_planner_schema(engine) -> None:
    """Ensure newly added weekly planner columns exist on existing databases."""
    import sys

    try:
        insp = inspect(engine)
        if not insp.has_table("weeklyplanitem"):
            return
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE weeklyplanitem ADD COLUMN IF NOT EXISTS order_likelihood_score NUMERIC(6, 2) DEFAULT 0"))
            conn.execute(text("ALTER TABLE weeklyplanitem ADD COLUMN IF NOT EXISTS order_likelihood_confidence NUMERIC(5, 2) DEFAULT 0"))
            conn.execute(text("ALTER TABLE weeklyplanitem ADD COLUMN IF NOT EXISTS order_likelihood_reasons JSON"))
            conn.execute(text("ALTER TABLE weeklyplanitem ADD COLUMN IF NOT EXISTS likelihood_explanation TEXT"))
            conn.execute(text("ALTER TABLE weeklyplanitem ADD COLUMN IF NOT EXISTS recommended_next_steps JSON"))
        print("Weekly planner schema ensured", file=sys.stderr, flush=True)
    except Exception as e:
        print(f"Warning: could not ensure weekly planner schema: {e}", file=sys.stderr, flush=True)


def _ensure_weekly_plan_template_schema(engine) -> None:
    """Ensure weekly plan template table exists on existing databases."""
    import sys

    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS weeklyplantemplate (
                        id SERIAL PRIMARY KEY,
                        name VARCHAR NOT NULL,
                        description VARCHAR,
                        suggested_action VARCHAR(50) NOT NULL,
                        channel VARCHAR(20) NOT NULL,
                        subject_template VARCHAR,
                        body_template TEXT NOT NULL,
                        is_active BOOLEAN NOT NULL DEFAULT TRUE,
                        created_by_id INTEGER NOT NULL REFERENCES "user"(id),
                        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        CONSTRAINT uq_weekly_plan_template_action_channel UNIQUE (suggested_action, channel)
                    )
                    """
                )
            )
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_weeklyplantemplate_channel ON weeklyplantemplate (channel)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_weeklyplantemplate_is_active ON weeklyplantemplate (is_active)"))
        print("Weekly plan template schema ensured", file=sys.stderr, flush=True)
    except Exception as e:
        print(f"Warning: could not ensure weekly plan template schema: {e}", file=sys.stderr, flush=True)


def _ensure_sales_document_storage_schema(engine) -> None:
    """Ensure Cloudinary metadata columns exist for reusable sales documents."""
    import sys

    try:
        inspector = inspect(engine)
        if not inspector.has_table("salesdocument"):
            return

        columns = {col["name"] for col in inspector.get_columns("salesdocument")}
        with engine.begin() as conn:
            if "cloudinary_public_id" not in columns:
                conn.execute(text("ALTER TABLE salesdocument ADD COLUMN cloudinary_public_id VARCHAR(255)"))
            if "cloudinary_resource_type" not in columns:
                conn.execute(text("ALTER TABLE salesdocument ADD COLUMN cloudinary_resource_type VARCHAR(50)"))
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_salesdocument_cloudinary_public_id "
                    "ON salesdocument (cloudinary_public_id)"
                )
            )
        print("Sales document storage schema ensured", file=sys.stderr, flush=True)
    except Exception as e:
        print(f"Warning: could not ensure sales document storage schema: {e}", file=sys.stderr, flush=True)


def _ensure_order_addon_schema(engine) -> None:
    """Add parent_order_id and addon_sequence columns for add-on orders; make quote_id nullable."""
    import sys
    import sqlalchemy

    try:
        insp = sqlalchemy.inspect(engine)
        if not insp.has_table("customer_order"):
            return

        columns = {col["name"] for col in insp.get_columns("customer_order")}
        is_postgres = engine.dialect.name == "postgresql"

        with engine.begin() as conn:
            # Add parent_order_id column
            if "parent_order_id" not in columns:
                conn.execute(sqlalchemy.text(
                    "ALTER TABLE customer_order ADD COLUMN parent_order_id INTEGER"
                ))
                print("✓ Added parent_order_id column to customer_order", file=sys.stderr, flush=True)
            
            # Add FK constraint (idempotent for PostgreSQL, skip for SQLite)
            if is_postgres:
                try:
                    # Check if constraint already exists
                    result = conn.execute(sqlalchemy.text("""
                        SELECT 1 FROM pg_constraint 
                        WHERE conname = 'fk_customer_order_parent' AND conrelid = 'customer_order'::regclass
                    """))
                    if result.fetchone() is None:
                        conn.execute(sqlalchemy.text(
                            "ALTER TABLE customer_order ADD CONSTRAINT fk_customer_order_parent "
                            "FOREIGN KEY (parent_order_id) REFERENCES customer_order(id)"
                        ))
                        print("✓ Added FK constraint fk_customer_order_parent", file=sys.stderr, flush=True)
                except Exception as e:
                    if "already exists" not in str(e).lower():
                        print(f"Note: FK constraint status: {e}", file=sys.stderr, flush=True)
            
            # Add index (idempotent)
            if is_postgres:
                conn.execute(sqlalchemy.text(
                    "CREATE INDEX IF NOT EXISTS ix_customer_order_parent_order_id ON customer_order(parent_order_id)"
                ))
                print("✓ Ensured index ix_customer_order_parent_order_id", file=sys.stderr, flush=True)

            # Add addon_sequence column
            if "addon_sequence" not in columns:
                conn.execute(sqlalchemy.text(
                    "ALTER TABLE customer_order ADD COLUMN addon_sequence INTEGER"
                ))
                print("✓ Added addon_sequence to customer_order", file=sys.stderr, flush=True)

            # Make quote_id nullable (idempotent)
            if is_postgres:
                try:
                    conn.execute(sqlalchemy.text(
                        "ALTER TABLE customer_order ALTER COLUMN quote_id DROP NOT NULL"
                    ))
                    print("✓ Made quote_id nullable on customer_order", file=sys.stderr, flush=True)
                except Exception as e:
                    # Already nullable or column doesn't have NOT NULL
                    if "does not exist" not in str(e).lower() and "not null constraint" not in str(e).lower():
                        print(f"Note: quote_id already nullable or {e}", file=sys.stderr, flush=True)

            # Drop unique constraint on quote_id, create regular index
            # Unique constraints allow multiple NULLs in PostgreSQL, but we need clarity
            if is_postgres:
                try:
                    # Find existing unique constraint name
                    result = conn.execute(sqlalchemy.text("""
                        SELECT conname FROM pg_constraint 
                        WHERE conrelid = 'customer_order'::regclass 
                        AND contype = 'u' 
                        AND array_to_string(conkey, ',') = (
                            SELECT string_agg(attnum::text, ',') 
                            FROM pg_attribute 
                            WHERE attrelid = 'customer_order'::regclass 
                            AND attname = 'quote_id'
                        )
                    """))
                    constraint_row = result.fetchone()
                    if constraint_row:
                        constraint_name = constraint_row[0]
                        conn.execute(sqlalchemy.text(
                            f"ALTER TABLE customer_order DROP CONSTRAINT {constraint_name}"
                        ))
                        print(f"✓ Dropped unique constraint {constraint_name} on quote_id", file=sys.stderr, flush=True)
                    
                    # Create non-unique index (idempotent)
                    conn.execute(sqlalchemy.text(
                        "CREATE INDEX IF NOT EXISTS ix_customer_order_quote_id ON customer_order(quote_id)"
                    ))
                    print("✓ Ensured index ix_customer_order_quote_id (non-unique)", file=sys.stderr, flush=True)
                except Exception as e:
                    print(f"Note: quote_id index/constraint handling: {e}", file=sys.stderr, flush=True)

    except Exception as e:
        print(f"⚠ Error in _ensure_order_addon_schema: {e}", file=sys.stderr, flush=True)
        import traceback
        print(traceback.format_exc(), file=sys.stderr, flush=True)


# Pre-qualify leads must not generate stale reminders for sales.
PRE_QUALIFY_STALE_RULE_NAMES = (
    "NEW_LEAD_STALE",
    "CONTACT_ATTEMPTED_STALE",
    "ENGAGED_STALE",
)


def backfill_default_reminder_rules(session: Session) -> None:
    """Insert any canonical default ReminderRule rows missing by rule_name (fixes partial legacy seeds).

    Skips rule_names present in DeletedReminderRuleName so deliberately deleted defaults stay gone.
    """
    import sys

    from sqlmodel import select

    from app.models import (
        DeletedReminderRuleName,
        ReminderRule,
        ReminderPriority,
        SuggestedAction,
    )

    existing = set(session.exec(select(ReminderRule.rule_name)).all())
    suppressed = set(session.exec(select(DeletedReminderRuleName.rule_name)).all())
    default_rules = [
        ReminderRule(
            rule_name="QUALIFIED_STALE",
            entity_type="LEAD",
            status="QUALIFIED",
            threshold_minutes=10080,
            check_type="LAST_ACTIVITY",
            is_active=True,
            priority=ReminderPriority.MEDIUM,
            suggested_action=SuggestedAction.CONTACT_CUSTOMER,
        ),
        ReminderRule(
            rule_name="QUOTED_STALE",
            entity_type="LEAD",
            status="QUOTED",
            threshold_minutes=7200,
            check_type="LAST_ACTIVITY",
            is_active=True,
            priority=ReminderPriority.HIGH,
            suggested_action=SuggestedAction.FOLLOW_UP,
        ),
        ReminderRule(
            rule_name="QUOTE_SENT_STALE",
            entity_type="QUOTE",
            status="SENT",
            threshold_minutes=10080,
            check_type="SENT_DATE",
            is_active=True,
            priority=ReminderPriority.HIGH,
            suggested_action=SuggestedAction.RESEND_QUOTE,
        ),
        ReminderRule(
            rule_name="QUOTE_EXPIRED",
            entity_type="QUOTE",
            status=None,
            threshold_minutes=0,
            check_type="VALID_UNTIL",
            is_active=True,
            priority=ReminderPriority.URGENT,
            suggested_action=SuggestedAction.REVIEW_QUOTE,
        ),
        ReminderRule(
            rule_name="QUOTE_NOT_OPENED_48H",
            entity_type="QUOTE",
            status="SENT",
            threshold_minutes=2880,
            check_type="SENT_NOT_OPENED",
            is_active=True,
            priority=ReminderPriority.HIGH,
            suggested_action=SuggestedAction.RESEND_QUOTE,
        ),
        ReminderRule(
            rule_name="QUOTE_OPENED_NO_REPLY",
            entity_type="QUOTE",
            status="SENT",
            threshold_minutes=7200,
            check_type="OPENED_NO_REPLY",
            is_active=True,
            priority=ReminderPriority.HIGH,
            suggested_action=SuggestedAction.PHONE_CALL,
        ),
    ]
    to_add = [r for r in default_rules if r.rule_name not in existing and r.rule_name not in suppressed]
    for rule in to_add:
        session.add(rule)
    if to_add:
        session.commit()
        print(f"Backfilled {len(to_add)} default reminder rules", file=sys.stderr, flush=True)


def cleanup_pre_qualify_stale_reminders(session: Session) -> None:
    """Remove pre-qualify stale rules, suppress reseed, and dismiss open LEAD_STALE for those leads."""
    import sys
    from datetime import datetime

    from sqlmodel import and_, select

    from app.lead_delete import PRE_QUALIFY_SPAM_STATUSES
    from app.models import (
        CustomerOutreachSend,
        DeletedReminderRuleName,
        Lead,
        Reminder,
        ReminderRule,
        ReminderType,
    )

    changed = False

    for rule_name in PRE_QUALIFY_STALE_RULE_NAMES:
        rule = session.exec(
            select(ReminderRule).where(ReminderRule.rule_name == rule_name)
        ).first()
        if rule:
            sends = session.exec(
                select(CustomerOutreachSend).where(
                    CustomerOutreachSend.reminder_rule_id == rule.id
                )
            ).all()
            for send in sends:
                session.delete(send)
            session.delete(rule)
            changed = True

        if not session.get(DeletedReminderRuleName, rule_name):
            session.add(DeletedReminderRuleName(rule_name=rule_name))
            changed = True

    open_stale = session.exec(
        select(Reminder)
        .join(Lead, Lead.id == Reminder.lead_id)
        .where(
            and_(
                Reminder.reminder_type == ReminderType.LEAD_STALE,
                Reminder.dismissed_at.is_(None),
                Reminder.acted_upon_at.is_(None),
                Lead.status.in_(tuple(PRE_QUALIFY_SPAM_STATUSES)),
            )
        )
    ).all()
    now = datetime.utcnow()
    for reminder in open_stale:
        reminder.dismissed_at = now
        reminder.resolution_notes = "Auto-dismissed: stale reminders no longer apply before qualification"
        session.add(reminder)
        changed = True

    if changed:
        session.commit()
        print(
            f"Cleaned up pre-qualify stale reminders "
            f"(dismissed {len(open_stale)} open LEAD_STALE)",
            file=sys.stderr,
            flush=True,
        )


def _default_review_request_sms_body() -> str:
    return (
        "Hi {{ customer.name }}, thank you for choosing "
        "{{ company.trading_name or company.company_name }}! "
        "We would love your feedback — leave a review here: {{ review.hub_url }}"
    )


def _default_review_request_email_subject() -> str:
    return "We would love your feedback"


def _default_returning_review_request_sms_body() -> str:
    return (
        "Hi {{ customer.name }}, welcome back to "
        "{{ company.trading_name or company.company_name }}! "
        "Leave reviews on {{ review.min_reviews_for_gift }} platforms and claim your "
        "{{ review.free_gift_title }}: {{ review.hub_url }}"
    )


def _default_returning_review_request_email_subject() -> str:
    return "Welcome back — claim your {{ review.free_gift_title }}"


def _default_returning_review_request_email_body() -> str:
    return (
        "<p>Hi {{ customer.name }},</p>"
        "<p>Welcome back to {{ company.trading_name or company.company_name }}! "
        "Thank you for choosing us again.</p>"
        "<p>Leave reviews on at least {{ review.min_reviews_for_gift }} platforms "
        "and claim your <strong>{{ review.free_gift_title }}</strong>:</p>"
        "<p><a href=\"{{ review.hub_url }}\">Leave your reviews</a></p>"
        "{% if review.free_gift_terms %}"
        "<p><em>{{ review.free_gift_terms }}</em></p>"
        "{% endif %}"
        "<p>Thank you again for your continued business.</p>"
    )


def _default_review_request_email_body() -> str:
    return (
        "<p>Hi {{ customer.name }},</p>"
        "<p>Thank you for choosing {{ company.trading_name or company.company_name }}. "
        "We hope you are delighted with your installation.</p>"
        "<p>If you have a moment, we would really appreciate a review:</p>"
        "<ul>"
        "<li><a href=\"{{ review.google_url }}\">Google review</a></li>"
        "<li><a href=\"{{ review.facebook_url }}\">Facebook review</a></li>"
        "<li><a href=\"{{ review.trustpilot_url }}\">Trustpilot review</a></li>"
        "</ul>"
        "{% if review.hub_url %}"
        "<p><a href=\"{{ review.hub_url }}\">View all review options on one page</a> "
        "(recommended on mobile).</p>"
        "{% endif %}"
        "{% if review.prize_draw_url %}"
        "<p>Leave reviews on at least two platforms and you can enter our monthly prize draw "
        "(<strong>{{ review.prize_draw_title }}</strong>): "
        "<a href=\"{{ review.prize_draw_url }}\">Enter the prize draw</a>.</p>"
        "{% endif %}"
        "<p>Thank you again for your business.</p>"
    )


def _template_missing_prize_draw(body: str | None) -> bool:
    if not body:
        return True
    return "prize_draw" not in body


def _template_missing_hub_url(body: str | None) -> bool:
    if not body:
        return True
    return "hub_url" not in body


def backfill_review_request_templates(session: Session) -> None:
    """Seed and refresh post-install review SMS/email templates."""
    import sys

    from sqlmodel import select

    from app.models import CompanySettings, EmailTemplate, SmsTemplate, User, UserRole

    settings = session.exec(select(CompanySettings).limit(1)).first()
    if not settings:
        return

    director = session.exec(select(User).where(User.role == UserRole.DIRECTOR).limit(1)).first()
    if not director:
        director = session.exec(select(User).limit(1)).first()
    if not director:
        return

    sms_body = _default_review_request_sms_body()
    email_subject = _default_review_request_email_subject()
    email_body = _default_review_request_email_body()

    changed = False

    existing_sms = session.exec(
        select(SmsTemplate).where(SmsTemplate.name == "Post-Install Review Request")
    ).first()
    if not existing_sms:
        existing_sms = SmsTemplate(
            name="Post-Install Review Request",
            body_template=sms_body,
            created_by_id=director.id,
        )
        session.add(existing_sms)
        session.flush()
        changed = True
    elif _template_missing_hub_url(existing_sms.body_template):
        existing_sms.body_template = sms_body
        session.add(existing_sms)
        changed = True

    existing_email = session.exec(
        select(EmailTemplate).where(EmailTemplate.name == "Post-Install Review Request")
    ).first()
    if not existing_email:
        existing_email = EmailTemplate(
            name="Post-Install Review Request",
            subject_template=email_subject,
            body_template=email_body,
            created_by_id=director.id,
        )
        session.add(existing_email)
        session.flush()
        changed = True
    elif _template_missing_prize_draw(existing_email.body_template) or _template_missing_hub_url(
        existing_email.body_template
    ):
        existing_email.body_template = email_body
        session.add(existing_email)
        changed = True

    if not settings.review_request_sms_template_id:
        settings.review_request_sms_template_id = existing_sms.id
        changed = True
    else:
        linked_sms = session.get(SmsTemplate, settings.review_request_sms_template_id)
        if linked_sms and linked_sms.id != existing_sms.id and _template_missing_hub_url(
            linked_sms.body_template
        ):
            linked_sms.body_template = sms_body
            session.add(linked_sms)
            changed = True

    if not settings.review_request_email_template_id:
        settings.review_request_email_template_id = existing_email.id
        changed = True
    else:
        linked_email = session.get(EmailTemplate, settings.review_request_email_template_id)
        if linked_email and linked_email.id != existing_email.id and (
            _template_missing_prize_draw(linked_email.body_template)
            or _template_missing_hub_url(linked_email.body_template)
        ):
            linked_email.body_template = email_body
            session.add(linked_email)
            changed = True

    if changed:
        session.add(settings)
        session.commit()
        print("Backfilled post-install review request templates", file=sys.stderr, flush=True)


def backfill_returning_review_request_templates(session: Session) -> None:
    """Seed returning-customer review SMS/email templates and link when unset."""
    import sys

    from sqlmodel import select

    from app.models import CompanySettings, EmailTemplate, SmsTemplate, User, UserRole

    settings = session.exec(select(CompanySettings).limit(1)).first()
    if not settings:
        return

    director = session.exec(select(User).where(User.role == UserRole.DIRECTOR).limit(1)).first()
    if not director:
        director = session.exec(select(User).limit(1)).first()
    if not director:
        return

    sms_body = _default_returning_review_request_sms_body()
    email_subject = _default_returning_review_request_email_subject()
    email_body = _default_returning_review_request_email_body()

    changed = False

    existing_sms = session.exec(
        select(SmsTemplate).where(SmsTemplate.name == "Post-Install Review Request (Returning)")
    ).first()
    if not existing_sms:
        existing_sms = SmsTemplate(
            name="Post-Install Review Request (Returning)",
            body_template=sms_body,
            created_by_id=director.id,
        )
        session.add(existing_sms)
        session.flush()
        changed = True

    existing_email = session.exec(
        select(EmailTemplate).where(EmailTemplate.name == "Post-Install Review Request (Returning)")
    ).first()
    if not existing_email:
        existing_email = EmailTemplate(
            name="Post-Install Review Request (Returning)",
            subject_template=email_subject,
            body_template=email_body,
            created_by_id=director.id,
        )
        session.add(existing_email)
        session.flush()
        changed = True

    if not settings.review_returning_sms_template_id:
        settings.review_returning_sms_template_id = existing_sms.id
        changed = True
    if not settings.review_returning_email_template_id:
        settings.review_returning_email_template_id = existing_email.id
        changed = True

    if changed:
        session.add(settings)
        session.commit()
        print("Backfilled returning-customer review request templates", file=sys.stderr, flush=True)


def _default_prize_draw_congratulations_sms_body() -> str:
    return (
        "🎉 Congratulations {{ customer.name }}! You've won our {{ prize_draw.title }} "
        "({{ prize_draw.month }}) 🏆 We'll be in touch soon to arrange your prize. "
        "— {{ company.trading_name or company.company_name }} 🎊"
    )


def _template_missing_prize_draw_sms_celebration(body: str | None) -> bool:
    if not body:
        return True
    return "🎉" not in body


def _default_prize_draw_congratulations_email_subject() -> str:
    return "Congratulations — you won {{ prize_draw.title }}"


def _default_prize_draw_congratulations_email_body() -> str:
    return (
        '<table width="100%" cellpadding="0" cellspacing="0" role="presentation">'
        '<tr><td align="center" style="background:#fef3c7;padding:16px;border-radius:8px 8px 0 0;">'
        '<img src="{{ prize_draw.celebration_banner_url }}" alt="Congratulations!" width="520" '
        'style="max-width:100%;display:block;" />'
        '<p style="font-size:28px;margin:12px 0 0;">🎉 🎊 🏆</p>'
        "</td></tr>"
        '<tr><td style="padding:20px;">'
        "<p>Hi {{ customer.name }},</p>"
        "<p>Congratulations! You are the winner of our <strong>{{ prize_draw.title }}</strong> "
        "for {{ prize_draw.month }}.</p>"
        "<p>Thank you for leaving your reviews — we'll be in touch soon to arrange your prize.</p>"
        "<p>{{ company.trading_name or company.company_name }}</p>"
        "</td></tr></table>"
    )


def _template_missing_celebration_banner(body: str | None) -> bool:
    if not body:
        return True
    return "celebration_banner_url" not in body and "prize-draw-celebration" not in body


def backfill_prize_draw_congratulations_templates(session: Session) -> None:
    """Seed prize draw winner congratulations SMS/email templates."""
    import sys

    from sqlmodel import select

    from app.models import CompanySettings, EmailTemplate, SmsTemplate, User, UserRole

    settings = session.exec(select(CompanySettings).limit(1)).first()
    if not settings:
        return

    director = session.exec(select(User).where(User.role == UserRole.DIRECTOR).limit(1)).first()
    if not director:
        director = session.exec(select(User).limit(1)).first()
    if not director:
        return

    sms_body = _default_prize_draw_congratulations_sms_body()
    email_subject = _default_prize_draw_congratulations_email_subject()
    email_body = _default_prize_draw_congratulations_email_body()

    changed = False

    existing_sms = session.exec(
        select(SmsTemplate).where(SmsTemplate.name == "Prize Draw Winner Congratulations")
    ).first()
    if not existing_sms:
        existing_sms = SmsTemplate(
            name="Prize Draw Winner Congratulations",
            body_template=sms_body,
            created_by_id=director.id,
        )
        session.add(existing_sms)
        session.flush()
        changed = True
    elif _template_missing_prize_draw_sms_celebration(existing_sms.body_template):
        existing_sms.body_template = sms_body
        session.add(existing_sms)
        changed = True

    existing_email = session.exec(
        select(EmailTemplate).where(EmailTemplate.name == "Prize Draw Winner Congratulations")
    ).first()
    if not existing_email:
        existing_email = EmailTemplate(
            name="Prize Draw Winner Congratulations",
            subject_template=email_subject,
            body_template=email_body,
            created_by_id=director.id,
        )
        session.add(existing_email)
        session.flush()
        changed = True
    elif _template_missing_celebration_banner(existing_email.body_template):
        existing_email.body_template = email_body
        session.add(existing_email)
        changed = True

    if not settings.review_prize_draw_congratulations_sms_template_id:
        settings.review_prize_draw_congratulations_sms_template_id = existing_sms.id
        changed = True
    if not settings.review_prize_draw_congratulations_email_template_id:
        settings.review_prize_draw_congratulations_email_template_id = existing_email.id
        changed = True
    else:
        linked_sms = session.get(SmsTemplate, settings.review_prize_draw_congratulations_sms_template_id)
        if linked_sms and linked_sms.id != existing_sms.id and _template_missing_prize_draw_sms_celebration(
            linked_sms.body_template
        ):
            linked_sms.body_template = sms_body
            session.add(linked_sms)
            changed = True

    if settings.review_prize_draw_congratulations_email_template_id:
        linked_email = session.get(
            EmailTemplate, settings.review_prize_draw_congratulations_email_template_id
        )
        if linked_email and linked_email.id != existing_email.id and _template_missing_celebration_banner(
            linked_email.body_template
        ):
            linked_email.body_template = email_body
            session.add(linked_email)
            changed = True

    if changed:
        session.add(settings)
        session.commit()
        print("Backfilled prize draw congratulations templates", file=sys.stderr, flush=True)


def _ensure_userrole_enum_values(engine) -> None:
    """Allow MARKETING/VIEWER on the PostgreSQL userrole enum (no-op on SQLite)."""
    import sys

    for value in ("MARKETING", "VIEWER"):
        try:
            inspector = inspect(engine)
            if not inspector.has_table("user"):
                return
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TYPE userrole ADD VALUE IF NOT EXISTS '{value}'"))
            print(f"Ensured userrole enum value: {value}", file=sys.stderr, flush=True)
        except Exception as exc:
            error_str = str(exc).lower()
            if (
                "already exists" not in error_str
                and "does not exist" not in error_str
                and "sqlite" not in error_str
                and "unknown type" not in error_str
            ):
                print(f"Warning: could not add userrole value {value}: {exc}", file=sys.stderr, flush=True)


def _ensure_userrole_marketing(engine) -> None:
    """Back-compat alias used by older call sites."""
    _ensure_userrole_enum_values(engine)


def _ensure_activitytype_messenger_values(engine) -> None:
    """Make sure every ActivityType value exists on the PostgreSQL activitytype enum."""
    import sys

    try:
        inspector = inspect(engine)
        if not inspector.has_table("activity"):
            return
        from app.models import ActivityType

        for value in (item.value for item in ActivityType):
            try:
                with engine.begin() as conn:
                    conn.execute(text(f"ALTER TYPE activitytype ADD VALUE IF NOT EXISTS '{value}'"))
                print(f"Ensured activitytype enum value: {value}", file=sys.stderr, flush=True)
            except Exception as exc:
                error_str = str(exc).lower()
                if (
                    "already exists" not in error_str
                    and "does not exist" not in error_str
                    and "sqlite" not in error_str
                    and "unknown type" not in error_str
                ):
                    print(
                        f"Warning: could not add activitytype value {value}: {exc}",
                        file=sys.stderr,
                        flush=True,
                    )
    except Exception as exc:
        print(f"Warning: could not ensure activitytype messenger values: {exc}", file=sys.stderr, flush=True)


def _ensure_leadsource_enum_values(engine) -> None:
    """Allow EBAY and PPC CSGB on the PostgreSQL leadsource enum (no-op on SQLite)."""
    import sys

    try:
        inspector = inspect(engine)
        if not inspector.has_table("lead"):
            return
        with engine.begin() as conn:
            conn.execute(text("ALTER TYPE leadsource ADD VALUE IF NOT EXISTS 'EBAY'"))
            conn.execute(text("ALTER TYPE leadsource ADD VALUE IF NOT EXISTS 'PPC CSGB'"))
        print("Ensured leadsource enum values: EBAY, PPC CSGB", file=sys.stderr, flush=True)
    except Exception as exc:
        error_str = str(exc).lower()
        if (
            "already exists" not in error_str
            and "does not exist" not in error_str
            and "sqlite" not in error_str
            and "unknown type" not in error_str
        ):
            print(f"Warning: could not add leadsource values: {exc}", file=sys.stderr, flush=True)


def _ensure_user_leave_schema(engine) -> None:
    """Add on_leave / leave_until / token_version columns for leave lock and JWT revocation."""
    import sys

    try:
        inspector = inspect(engine)
        if not inspector.has_table("user"):
            return
        with engine.begin() as conn:
            conn.execute(
                text('ALTER TABLE "user" ADD COLUMN IF NOT EXISTS on_leave BOOLEAN NOT NULL DEFAULT FALSE')
            )
            conn.execute(text('ALTER TABLE "user" ADD COLUMN IF NOT EXISTS leave_until DATE'))
            conn.execute(
                text('ALTER TABLE "user" ADD COLUMN IF NOT EXISTS token_version INTEGER NOT NULL DEFAULT 0')
            )
        print("User leave/token_version schema ensured", file=sys.stderr, flush=True)
    except Exception as exc:
        print(f"Warning: could not ensure user leave schema: {exc}", file=sys.stderr, flush=True)


def _ensure_customer_tracking_pixel_tokens(engine) -> None:
    """Add tracking_pixel_token and backfill unguessable values for existing customers."""
    import secrets
    import sys

    from sqlmodel import select

    try:
        inspector = inspect(engine)
        if not inspector.has_table("customer"):
            return
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE customer ADD COLUMN IF NOT EXISTS tracking_pixel_token VARCHAR(255)"
                )
            )
        with Session(engine) as session:
            from app.models import Customer

            rows = session.exec(
                select(Customer).where(
                    (Customer.tracking_pixel_token.is_(None))
                    | (Customer.tracking_pixel_token == "")
                )
            ).all()
            for customer in rows:
                customer.tracking_pixel_token = secrets.token_urlsafe(32)
                session.add(customer)
            if rows:
                session.commit()
                print(
                    f"Backfilled tracking_pixel_token for {len(rows)} customer(s)",
                    file=sys.stderr,
                    flush=True,
                )
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS ix_customer_tracking_pixel_token "
                    "ON customer (tracking_pixel_token)"
                )
            )
    except Exception as exc:
        print(
            f"Warning: could not ensure customer tracking_pixel_token: {exc}",
            file=sys.stderr,
            flush=True,
        )


def _ensure_awaiting_planning_permission_schema(engine) -> None:
    """Add awaiting planning permission flag to quotes (excludes from chase/reminders)."""
    import sys

    is_pg = getattr(engine.dialect, "name", "") == "postgresql"
    if not is_pg:
        return

    from sqlalchemy import inspect as sqla_inspect

    insp = sqla_inspect(engine)
    if not insp.has_table("quote"):
        return

    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE quote ADD COLUMN IF NOT EXISTS awaiting_planning_permission BOOLEAN NOT NULL DEFAULT FALSE"
                )
            )
            conn.execute(
                text(
                    "ALTER TABLE quote ADD COLUMN IF NOT EXISTS awaiting_planning_permission_set_by_id INTEGER"
                )
            )
            conn.execute(
                text(
                    "ALTER TABLE quote ADD COLUMN IF NOT EXISTS awaiting_planning_permission_set_at TIMESTAMP"
                )
            )
            conn.execute(
                text(
                    "ALTER TABLE quote ADD COLUMN IF NOT EXISTS awaiting_planning_permission_note TEXT"
                )
            )
            conn.execute(
                text(
                    "ALTER TABLE quote ADD COLUMN IF NOT EXISTS awaiting_planning_permission_expected_decision_date DATE"
                )
            )
        print(
            "[awaiting_planning_permission] Ensured quote awaiting_planning_permission columns",
            file=sys.stderr,
            flush=True,
        )
    except Exception as e:
        err = str(e).lower()
        if "already exists" not in err and "duplicate" not in err:
            print(
                f"[awaiting_planning_permission] Error adding columns: {e}",
                file=sys.stderr,
                flush=True,
            )

    if is_pg:
        try:
            with engine.begin() as conn:
                conn.execute(
                    text(
                        """
                        DO $$
                        BEGIN
                            IF NOT EXISTS (
                                SELECT 1 FROM pg_constraint WHERE conname = 'fk_quote_awaiting_planning_set_by_user'
                            ) THEN
                                ALTER TABLE quote
                                ADD CONSTRAINT fk_quote_awaiting_planning_set_by_user
                                FOREIGN KEY (awaiting_planning_permission_set_by_id) REFERENCES "user"(id);
                            END IF;
                        END $$;
                        """
                    )
                )
            print(
                "[awaiting_planning_permission] Ensured awaiting_planning_permission_set_by_id FK",
                file=sys.stderr,
                flush=True,
            )
        except Exception as e:
            err = str(e).lower()
            if "already exists" not in err and "duplicate" not in err:
                print(
                    f"[awaiting_planning_permission] Error adding FK: {e}",
                    file=sys.stderr,
                    flush=True,
                )

    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_quote_awaiting_planning_permission ON quote (awaiting_planning_permission) WHERE awaiting_planning_permission = TRUE"
                )
            )
        print(
            "[awaiting_planning_permission] Ensured quote awaiting_planning_permission index",
            file=sys.stderr,
            flush=True,
        )
    except Exception as e:
        err = str(e).lower()
        if "already exists" not in err and "duplicate" not in err:
            print(
                f"[awaiting_planning_permission] Error adding index: {e}",
                file=sys.stderr,
                flush=True,
            )


def create_db_and_tables():
    """Create all tables and migrate existing data."""
    import sys
    from datetime import datetime, date
    
    # Ensure all models (including Order, OrderItem) are registered before create_all
    from app import models  # noqa: F401
    _ = models
    print("Creating tables...", file=sys.stderr, flush=True)
    SQLModel.metadata.create_all(engine)
    print("Tables created/verified", file=sys.stderr, flush=True)
    # Critical: run before the big migration try — that block catches broad exceptions and can skip later steps.
    _ensure_facebook_advert_schema(engine)
    _ensure_archive_columns(engine)
    _ensure_quote_payment_link_url_column(engine)
    _ensure_default_payment_link_url_column(engine)
    _ensure_quote_on_hold_at_column(engine)
    _ensure_quote_rejected_by_id_column(engine)
    _ensure_orderitem_line_type_column(engine)
    _ensure_dealer_portal_schema(engine)
    _ensure_userrole_enum_values(engine)
    _ensure_activitytype_messenger_values(engine)
    _ensure_leadsource_enum_values(engine)
    _ensure_user_leave_schema(engine)
    _ensure_customer_tracking_pixel_tokens(engine)
    _ensure_weekly_planner_schema(engine)
    _ensure_weekly_plan_template_schema(engine)
    _ensure_sales_document_storage_schema(engine)
    _ensure_awaiting_planning_permission_schema(engine)
    _ensure_order_addon_schema(engine)

    # Migration logic for Customer model separation
    try:
        print("Checking for migration needs...", file=sys.stderr, flush=True)
        inspector = inspect(engine)
        
        has_customer_table = inspector.has_table("customer")
        has_lead_table = inspector.has_table("lead")
        has_activity_table = inspector.has_table("activity")
        has_quote_table = inspector.has_table("quote")
        has_customer_order_table = inspector.has_table("customer_order")
        has_orderitem_table = inspector.has_table("orderitem")
        has_company_settings_table = inspector.has_table("companysettings")

        # Ensure leadstatus enum contains CLOSED before any queries rely on it.
        if has_lead_table:
            try:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TYPE leadstatus ADD VALUE IF NOT EXISTS 'CLOSED'"))
                print("Ensured leadstatus enum value: CLOSED", file=sys.stderr, flush=True)
            except Exception as e:
                error_str = str(e).lower()
                if "already exists" not in error_str:
                    print(f"Warning: could not add leadstatus value CLOSED: {e}", file=sys.stderr, flush=True)

        if inspector.has_table("product"):
            try:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TYPE productcategory ADD VALUE IF NOT EXISTS 'CONFIGURATOR'"))
                print("Ensured productcategory enum value: CONFIGURATOR", file=sys.stderr, flush=True)
            except Exception as e:
                error_str = str(e).lower()
                if "already exists" not in error_str and "does not exist" not in error_str and "sqlite" not in error_str:
                    print(f"Warning: could not add productcategory value CONFIGURATOR: {e}", file=sys.stderr, flush=True)
        
        # Step 0a: Create order tables (customer_order, orderitem) if missing - order-from-quote feature
        if has_quote_table and (not has_customer_order_table or not has_orderitem_table):
            print("Creating order tables if missing...", file=sys.stderr, flush=True)
            try:
                with engine.begin() as conn:
                    if not has_customer_order_table:
                        conn.execute(text("""
                            CREATE TABLE IF NOT EXISTS customer_order (
                                id SERIAL PRIMARY KEY,
                                quote_id INTEGER NOT NULL UNIQUE REFERENCES quote(id),
                                customer_id INTEGER REFERENCES customer(id),
                                order_number VARCHAR(255) NOT NULL UNIQUE,
                                subtotal NUMERIC(10, 2) NOT NULL,
                                discount_total NUMERIC(10, 2) DEFAULT 0 NOT NULL,
                                total_amount NUMERIC(10, 2) NOT NULL,
                                deposit_amount NUMERIC(10, 2) DEFAULT 0 NOT NULL,
                                balance_amount NUMERIC(10, 2) DEFAULT 0 NOT NULL,
                                currency VARCHAR(10) DEFAULT 'GBP' NOT NULL,
                                terms_and_conditions TEXT,
                                notes TEXT,
                                created_by_id INTEGER NOT NULL REFERENCES "user"(id),
                                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL
                            )
                        """))
                        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_customer_order_order_number ON customer_order (order_number)"))
                        print("Created customer_order table", file=sys.stderr, flush=True)
                    if not has_orderitem_table:
                        conn.execute(text("""
                            CREATE TABLE IF NOT EXISTS orderitem (
                                id SERIAL PRIMARY KEY,
                                order_id INTEGER NOT NULL REFERENCES customer_order(id),
                                quote_item_id INTEGER REFERENCES quoteitem(id),
                                product_id INTEGER REFERENCES product(id),
                                description TEXT NOT NULL,
                                quantity NUMERIC(10, 2) DEFAULT 1 NOT NULL,
                                unit_price NUMERIC(10, 2) NOT NULL,
                                line_total NUMERIC(10, 2) NOT NULL,
                                discount_amount NUMERIC(10, 2) DEFAULT 0 NOT NULL,
                                final_line_total NUMERIC(10, 2) NOT NULL,
                                sort_order INTEGER DEFAULT 0 NOT NULL,
                                is_custom BOOLEAN DEFAULT FALSE NOT NULL
                            )
                        """))
                        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_orderitem_order_id ON orderitem (order_id)"))
                        print("Created orderitem table", file=sys.stderr, flush=True)
            except Exception as e:
                print(f"Error creating order tables: {e}", file=sys.stderr, flush=True)
                import traceback
                print(traceback.format_exc(), file=sys.stderr, flush=True)
        
        # Step 0a2: Add order status columns to customer_order if missing
        if has_customer_order_table or inspector.has_table("customer_order"):
            order_columns = [col["name"] for col in inspector.get_columns("customer_order")]
            for col_name in ("deposit_paid", "balance_paid", "paid_in_full", "installation_booked", "installation_completed"):
                if col_name not in order_columns:
                    try:
                        with engine.begin() as conn:
                            conn.execute(text(f"ALTER TABLE customer_order ADD COLUMN {col_name} BOOLEAN DEFAULT FALSE"))
                        print(f"Added {col_name} to customer_order", file=sys.stderr, flush=True)
                    except Exception as e:
                        if "already exists" not in str(e).lower():
                            print(f"Warning adding {col_name}: {e}", file=sys.stderr, flush=True)
            # Align legacy payment flags: paid_in_full / balance_paid imply all three.
            try:
                with engine.begin() as conn:
                    result = conn.execute(
                        text(
                            """
                            UPDATE customer_order
                            SET deposit_paid = TRUE,
                                balance_paid = TRUE,
                                paid_in_full = TRUE
                            WHERE (paid_in_full = TRUE OR balance_paid = TRUE)
                              AND (
                                COALESCE(deposit_paid, FALSE) = FALSE
                                OR COALESCE(balance_paid, FALSE) = FALSE
                                OR COALESCE(paid_in_full, FALSE) = FALSE
                              )
                            """
                        )
                    )
                    if result.rowcount:
                        print(
                            f"Backfilled payment flags on {result.rowcount} customer_order row(s)",
                            file=sys.stderr,
                            flush=True,
                        )
            except Exception as e:
                print(f"Warning backfilling payment flags: {e}", file=sys.stderr, flush=True)
            for col_name in ("invoice_number", "xero_invoice_id"):
                if col_name not in order_columns:
                    try:
                        with engine.begin() as conn:
                            if col_name == "invoice_number":
                                conn.execute(text("ALTER TABLE customer_order ADD COLUMN invoice_number VARCHAR(255)"))
                                conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_customer_order_invoice_number ON customer_order (invoice_number) WHERE invoice_number IS NOT NULL"))
                            else:
                                conn.execute(text("ALTER TABLE customer_order ADD COLUMN xero_invoice_id VARCHAR(255)"))
                        print(f"Added {col_name} to customer_order", file=sys.stderr, flush=True)
                    except Exception as e:
                        if "already exists" not in str(e).lower():
                            print(f"Warning adding {col_name}: {e}", file=sys.stderr, flush=True)
            # One-way travel time (hours) for production sync; nullable
            order_columns = [col["name"] for col in inspector.get_columns("customer_order")]
            if "payment_link_url" not in order_columns:
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text("ALTER TABLE customer_order ADD COLUMN payment_link_url VARCHAR(2048)")
                        )
                    print("Added payment_link_url to customer_order", file=sys.stderr, flush=True)
                except Exception as e:
                    if "already exists" not in str(e).lower():
                        print(f"Warning adding payment_link_url: {e}", file=sys.stderr, flush=True)
            order_columns = [col["name"] for col in inspector.get_columns("customer_order")]
            if "travel_time_hours_one_way" not in order_columns:
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE customer_order ADD COLUMN travel_time_hours_one_way NUMERIC(10, 4)"
                            )
                        )
                    print("Added travel_time_hours_one_way to customer_order", file=sys.stderr, flush=True)
                except Exception as e:
                    if "already exists" not in str(e).lower():
                        print(f"Warning adding travel_time_hours_one_way: {e}", file=sys.stderr, flush=True)
            order_columns = [col["name"] for col in inspector.get_columns("customer_order")]
            if "distance_miles_one_way" not in order_columns:
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE customer_order ADD COLUMN distance_miles_one_way NUMERIC(10, 2)"
                            )
                        )
                    print("Added distance_miles_one_way to customer_order", file=sys.stderr, flush=True)
                except Exception as e:
                    if "already exists" not in str(e).lower():
                        print(f"Warning adding distance_miles_one_way: {e}", file=sys.stderr, flush=True)
            order_columns = [col["name"] for col in inspector.get_columns("customer_order")]
            if "fulfillment_method" not in order_columns:
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE customer_order ADD COLUMN fulfillment_method VARCHAR(32) DEFAULT 'DELIVERY'"
                            )
                        )
                    print("Added fulfillment_method to customer_order", file=sys.stderr, flush=True)
                except Exception as e:
                    if "already exists" not in str(e).lower():
                        print(f"Warning adding fulfillment_method to customer_order: {e}", file=sys.stderr, flush=True)
            order_columns = [col["name"] for col in inspector.get_columns("customer_order")]
            _order_delivery_cols = [
                ("use_alternate_delivery_address", "BOOLEAN DEFAULT FALSE"),
                ("delivery_address_line1", "TEXT"),
                ("delivery_address_line2", "TEXT"),
                ("delivery_city", "TEXT"),
                ("delivery_county", "TEXT"),
                ("delivery_postcode", "TEXT"),
                ("delivery_country", "TEXT DEFAULT 'United Kingdom'"),
                ("delivery_location_notes", "TEXT"),
                ("delivery_what3words", "VARCHAR(128)"),
            ]
            for col_name, col_type in _order_delivery_cols:
                if col_name not in order_columns:
                    try:
                        with engine.begin() as conn:
                            conn.execute(
                                text(f"ALTER TABLE customer_order ADD COLUMN {col_name} {col_type}")
                            )
                        print(f"Added {col_name} to customer_order", file=sys.stderr, flush=True)
                    except Exception as e:
                        if "already exists" not in str(e).lower():
                            print(f"Warning adding {col_name} to customer_order: {e}", file=sys.stderr, flush=True)
                    order_columns = [col["name"] for col in inspector.get_columns("customer_order")]

        # Step 0a3: Create access_sheet_request table if missing
        has_access_sheet_table = inspector.has_table("accesssheetrequest")
        if has_customer_order_table and not has_access_sheet_table:
            print("Creating accesssheetrequest table...", file=sys.stderr, flush=True)
            try:
                with engine.begin() as conn:
                    conn.execute(text("""
                        CREATE TABLE IF NOT EXISTS accesssheetrequest (
                            id SERIAL PRIMARY KEY,
                            order_id INTEGER NOT NULL REFERENCES customer_order(id),
                            access_token VARCHAR(255) NOT NULL UNIQUE,
                            completed_at TIMESTAMP,
                            answers JSONB,
                            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
                            sent_at TIMESTAMP
                        )
                    """))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_accesssheetrequest_access_token ON accesssheetrequest (access_token)"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_accesssheetrequest_order_id ON accesssheetrequest (order_id)"))
                    print("Created accesssheetrequest table", file=sys.stderr, flush=True)
            except Exception as e:
                print(f"Error creating accesssheetrequest table: {e}", file=sys.stderr, flush=True)
                import traceback
                print(traceback.format_exc(), file=sys.stderr, flush=True)

        has_prize_draw_entry_table = inspector.has_table("reviewprizedrawentry")
        if has_customer_order_table and not has_prize_draw_entry_table:
            print("Creating reviewprizedrawentry table...", file=sys.stderr, flush=True)
            try:
                with engine.begin() as conn:
                    conn.execute(text("""
                        CREATE TABLE IF NOT EXISTS reviewprizedrawentry (
                            id SERIAL PRIMARY KEY,
                            order_id INTEGER REFERENCES customer_order(id),
                            customer_id INTEGER REFERENCES customer(id),
                            manual_name VARCHAR(255),
                            access_token VARCHAR(255) NOT NULL UNIQUE,
                            platforms_claimed JSONB DEFAULT '[]',
                            status VARCHAR(16) NOT NULL DEFAULT 'PENDING',
                            submitted_at TIMESTAMP,
                            reviewed_at TIMESTAMP,
                            reviewed_by_id INTEGER REFERENCES "user"(id),
                            rejection_note TEXT,
                            entry_month VARCHAR(7),
                            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL
                        )
                    """))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_reviewprizedrawentry_order_id ON reviewprizedrawentry (order_id)"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_reviewprizedrawentry_access_token ON reviewprizedrawentry (access_token)"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_reviewprizedrawentry_status ON reviewprizedrawentry (status)"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_reviewprizedrawentry_entry_month ON reviewprizedrawentry (entry_month)"))
                    print("Created reviewprizedrawentry table", file=sys.stderr, flush=True)
            except Exception as e:
                print(f"Error creating reviewprizedrawentry table: {e}", file=sys.stderr, flush=True)

        has_review_hub_table = inspector.has_table("reviewhubrequest")
        if has_customer_order_table and not has_review_hub_table:
            print("Creating reviewhubrequest table...", file=sys.stderr, flush=True)
            try:
                with engine.begin() as conn:
                    conn.execute(text("""
                        CREATE TABLE IF NOT EXISTS reviewhubrequest (
                            id SERIAL PRIMARY KEY,
                            order_id INTEGER NOT NULL REFERENCES customer_order(id),
                            access_token VARCHAR(255) NOT NULL UNIQUE,
                            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL
                        )
                    """))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_reviewhubrequest_order_id ON reviewhubrequest (order_id)"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_reviewhubrequest_access_token ON reviewhubrequest (access_token)"))
                    print("Created reviewhubrequest table", file=sys.stderr, flush=True)
            except Exception as e:
                print(f"Error creating reviewhubrequest table: {e}", file=sys.stderr, flush=True)

        has_prize_draw_winner_table = inspector.has_table("reviewprizedrawwinner")
        if not has_prize_draw_winner_table:
            print("Creating reviewprizedrawwinner table...", file=sys.stderr, flush=True)
            try:
                with engine.begin() as conn:
                    conn.execute(text("""
                        CREATE TABLE IF NOT EXISTS reviewprizedrawwinner (
                            id SERIAL PRIMARY KEY,
                            month VARCHAR(7) NOT NULL UNIQUE,
                            entry_id INTEGER NOT NULL REFERENCES reviewprizedrawentry(id),
                            picked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
                            picked_by_id INTEGER NOT NULL REFERENCES "user"(id)
                        )
                    """))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_reviewprizedrawwinner_month ON reviewprizedrawwinner (month)"))
                    print("Created reviewprizedrawwinner table", file=sys.stderr, flush=True)
            except Exception as e:
                print(f"Error creating reviewprizedrawwinner table: {e}", file=sys.stderr, flush=True)

        if inspector.has_table("reviewprizedrawwinner"):
            winner_columns = [col["name"] for col in inspector.get_columns("reviewprizedrawwinner")]
            prize_winner_cols = {
                "congratulations_sent_at": "TIMESTAMP",
                "congratulations_channel": "VARCHAR(8)",
                "congratulations_sent_by_id": 'INTEGER REFERENCES "user"(id)',
            }
            for col_name, col_type in prize_winner_cols.items():
                if col_name not in winner_columns:
                    try:
                        with engine.begin() as conn:
                            conn.execute(
                                text(f"ALTER TABLE reviewprizedrawwinner ADD COLUMN {col_name} {col_type}")
                            )
                        print(f"Added {col_name} to reviewprizedrawwinner", file=sys.stderr, flush=True)
                    except Exception as e:
                        error_str = str(e).lower()
                        if "already exists" not in error_str and "duplicate" not in error_str:
                            print(
                                f"Error adding {col_name} to reviewprizedrawwinner: {e}",
                                file=sys.stderr,
                                flush=True,
                            )

        if inspector.has_table("reviewprizedrawentry"):
            prize_entry_columns = [col["name"] for col in inspector.get_columns("reviewprizedrawentry")]
            if "manual_name" not in prize_entry_columns:
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE reviewprizedrawentry ADD COLUMN manual_name VARCHAR(255)"))
                    print("Added manual_name to reviewprizedrawentry", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(
                            f"Error adding manual_name to reviewprizedrawentry: {e}",
                            file=sys.stderr,
                            flush=True,
                        )
            try:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TABLE reviewprizedrawentry ALTER COLUMN order_id DROP NOT NULL"))
                    conn.execute(text("ALTER TABLE reviewprizedrawentry ALTER COLUMN customer_id DROP NOT NULL"))
            except Exception as e:
                error_str = str(e).lower()
                if "does not exist" not in error_str and "not found" not in error_str:
                    print(
                        f"Note: could not make prize draw order/customer nullable: {e}",
                        file=sys.stderr,
                        flush=True,
                    )

        has_configurator_invite_table = inspector.has_table("configuratorinvite")
        if not has_configurator_invite_table:
            print("Creating configuratorinvite table...", file=sys.stderr, flush=True)
            try:
                with engine.begin() as conn:
                    conn.execute(text("""
                        CREATE TABLE IF NOT EXISTS configuratorinvite (
                            id SERIAL PRIMARY KEY,
                            access_token VARCHAR(255) NOT NULL UNIQUE,
                            status VARCHAR(32) NOT NULL DEFAULT 'PENDING_DETAILS',
                            quote_id INTEGER REFERENCES quote(id),
                            lead_id INTEGER REFERENCES lead(id),
                            customer_id INTEGER REFERENCES customer(id),
                            created_by_id INTEGER REFERENCES "user"(id),
                            assigned_to_id INTEGER REFERENCES "user"(id),
                            campaign_slug VARCHAR(64),
                            submitted_at TIMESTAMP,
                            expires_at TIMESTAMP,
                            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
                            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL
                        )
                    """))
                    conn.execute(text(
                        "CREATE INDEX IF NOT EXISTS ix_configuratorinvite_access_token "
                        "ON configuratorinvite (access_token)"
                    ))
                    conn.execute(text(
                        "CREATE INDEX IF NOT EXISTS ix_configuratorinvite_status "
                        "ON configuratorinvite (status)"
                    ))
                    print("Created configuratorinvite table", file=sys.stderr, flush=True)
            except Exception as e:
                print(f"Error creating configuratorinvite table: {e}", file=sys.stderr, flush=True)
                import traceback
                print(traceback.format_exc(), file=sys.stderr, flush=True)

        if inspector.has_table("configuratorinvite"):
            configurator_invite_columns = [
                col["name"] for col in inspector.get_columns("configuratorinvite")
            ]
            if "staff_viewed_at" not in configurator_invite_columns:
                print(
                    "Adding staff_viewed_at column to configuratorinvite table...",
                    file=sys.stderr,
                    flush=True,
                )
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE configuratorinvite "
                                "ADD COLUMN staff_viewed_at TIMESTAMP"
                            )
                        )
                    print(
                        "Added staff_viewed_at column to configuratorinvite table",
                        file=sys.stderr,
                        flush=True,
                    )
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(
                            f"Error adding staff_viewed_at to configuratorinvite: {e}",
                            file=sys.stderr,
                            flush=True,
                        )
        
        # Step 0: Facebook Messenger - messenger_psid on Customer/Lead (run first so it's never skipped)
        if has_customer_table:
            customer_columns = [col['name'] for col in inspector.get_columns("customer")]
            if "messenger_psid" not in customer_columns:
                print("Adding messenger_psid column to customer table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE customer ADD COLUMN messenger_psid VARCHAR(255)"))
                        conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_customer_messenger_psid ON customer (messenger_psid) WHERE messenger_psid IS NOT NULL"))
                    print("Added messenger_psid column to customer table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding messenger_psid to customer: {e}", file=sys.stderr, flush=True)
            customer_columns = [col['name'] for col in inspector.get_columns("customer")]
            if "messenger_page_id" not in customer_columns:
                print("Adding messenger_page_id column to customer table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE customer ADD COLUMN messenger_page_id VARCHAR(64)"))
                        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_customer_messenger_page_id ON customer (messenger_page_id)"))
                    print("Added messenger_page_id column to customer table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding messenger_page_id to customer: {e}", file=sys.stderr, flush=True)
            if "source_system" not in customer_columns:
                print("Adding source_system column to customer table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE customer ADD COLUMN source_system VARCHAR(50)"))
                    print("Added source_system column to customer table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str:
                        print(f"Error adding source_system to customer: {e}", file=sys.stderr, flush=True)
            customer_columns = [col['name'] for col in inspector.get_columns("customer")]
            if "sms_bot_paused_until" not in customer_columns:
                print("Adding sms_bot_paused_until column to customer table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE customer ADD COLUMN sms_bot_paused_until TIMESTAMP"))
                    print("Added sms_bot_paused_until column to customer table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str:
                        print(f"Error adding sms_bot_paused_until to customer: {e}", file=sys.stderr, flush=True)
            customer_columns = [col["name"] for col in inspector.get_columns("customer")]
            if "sms_bot_suppress_auto_reply_before_utc" not in customer_columns:
                print(
                    "Adding sms_bot_suppress_auto_reply_before_utc column to customer table...",
                    file=sys.stderr,
                    flush=True,
                )
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE customer ADD COLUMN sms_bot_suppress_auto_reply_before_utc TIMESTAMP"
                            )
                        )
                    print(
                        "Added sms_bot_suppress_auto_reply_before_utc column to customer table",
                        file=sys.stderr,
                        flush=True,
                    )
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str:
                        print(
                            f"Error adding sms_bot_suppress_auto_reply_before_utc to customer: {e}",
                            file=sys.stderr,
                            flush=True,
                        )
            customer_columns = [col["name"] for col in inspector.get_columns("customer")]
            if "sms_bot_stopped" not in customer_columns:
                print("Adding sms_bot_stopped column to customer table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text("ALTER TABLE customer ADD COLUMN sms_bot_stopped BOOLEAN DEFAULT FALSE NOT NULL")
                        )
                    print("Added sms_bot_stopped column to customer table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding sms_bot_stopped to customer: {e}", file=sys.stderr, flush=True)
            customer_columns = [col["name"] for col in inspector.get_columns("customer")]
            if "automated_reminder_outreach_opt_out" not in customer_columns:
                print(
                    "Adding automated_reminder_outreach_opt_out column to customer table...",
                    file=sys.stderr,
                    flush=True,
                )
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE customer ADD COLUMN automated_reminder_outreach_opt_out "
                                "BOOLEAN DEFAULT FALSE NOT NULL"
                            )
                        )
                    print(
                        "Added automated_reminder_outreach_opt_out column to customer table",
                        file=sys.stderr,
                        flush=True,
                    )
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(
                            f"Error adding automated_reminder_outreach_opt_out to customer: {e}",
                            file=sys.stderr,
                            flush=True,
                        )
            customer_columns = [col["name"] for col in inspector.get_columns("customer")]
            if "wrong_email_address" not in customer_columns:
                print(
                    "Adding wrong_email_address column to customer table...",
                    file=sys.stderr,
                    flush=True,
                )
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE customer ADD COLUMN wrong_email_address "
                                "BOOLEAN DEFAULT FALSE NOT NULL"
                            )
                        )
                    print(
                        "Added wrong_email_address column to customer table",
                        file=sys.stderr,
                        flush=True,
                    )
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(
                            f"Error adding wrong_email_address to customer: {e}",
                            file=sys.stderr,
                            flush=True,
                        )
            customer_columns = [col["name"] for col in inspector.get_columns("customer")]
            if "alternative_phone" not in customer_columns:
                print(
                    "Adding alternative_phone column to customer table...",
                    file=sys.stderr,
                    flush=True,
                )
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE customer ADD COLUMN alternative_phone VARCHAR(255)"))
                    print(
                        "Added alternative_phone column to customer table",
                        file=sys.stderr,
                        flush=True,
                    )
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(
                            f"Error adding alternative_phone to customer: {e}",
                            file=sys.stderr,
                            flush=True,
                        )
            customer_columns = [col["name"] for col in inspector.get_columns("customer")]
            if "exclude_from_stats" not in customer_columns:
                print(
                    "Adding exclude_from_stats column to customer table...",
                    file=sys.stderr,
                    flush=True,
                )
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE customer ADD COLUMN exclude_from_stats "
                                "BOOLEAN DEFAULT FALSE NOT NULL"
                            )
                        )
                    print(
                        "Added exclude_from_stats column to customer table",
                        file=sys.stderr,
                        flush=True,
                    )
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(
                            f"Error adding exclude_from_stats to customer: {e}",
                            file=sys.stderr,
                            flush=True,
                        )
            customer_columns = [col["name"] for col in inspector.get_columns("customer")]
            if "what3words" not in customer_columns:
                print("Adding what3words column to customer table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE customer ADD COLUMN what3words VARCHAR(128)"))
                    print("Added what3words column to customer table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding what3words to customer: {e}", file=sys.stderr, flush=True)
        if has_lead_table:
            lead_columns = [col['name'] for col in inspector.get_columns("lead")]
            if "messenger_psid" not in lead_columns:
                print("Adding messenger_psid column to lead table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE lead ADD COLUMN messenger_psid VARCHAR(255)"))
                    print("Added messenger_psid column to lead table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding messenger_psid to lead: {e}", file=sys.stderr, flush=True)
            lead_columns = [col["name"] for col in inspector.get_columns("lead")]
            if "is_duplicate" not in lead_columns:
                print("Adding is_duplicate column to lead table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text("ALTER TABLE lead ADD COLUMN is_duplicate BOOLEAN DEFAULT FALSE NOT NULL")
                        )
                    print("Added is_duplicate to lead table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding is_duplicate to lead: {e}", file=sys.stderr, flush=True)
            lead_columns = [col["name"] for col in inspector.get_columns("lead")]
            if "primary_lead_id" not in lead_columns:
                print("Adding primary_lead_id column to lead table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE lead ADD COLUMN primary_lead_id INTEGER"))
                    print("Added primary_lead_id to lead table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding primary_lead_id to lead: {e}", file=sys.stderr, flush=True)
            lead_columns = [col["name"] for col in inspector.get_columns("lead")]
            if "duplicate_confidence" not in lead_columns:
                print("Adding duplicate_confidence column to lead table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE lead ADD COLUMN duplicate_confidence NUMERIC(5, 2)"))
                    print("Added duplicate_confidence to lead table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding duplicate_confidence to lead: {e}", file=sys.stderr, flush=True)
            lead_columns = [col["name"] for col in inspector.get_columns("lead")]
            if "duplicate_reason" not in lead_columns:
                print("Adding duplicate_reason column to lead table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE lead ADD COLUMN duplicate_reason TEXT"))
                    print("Added duplicate_reason to lead table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding duplicate_reason to lead: {e}", file=sys.stderr, flush=True)
            lead_columns = [col["name"] for col in inspector.get_columns("lead")]
            if "duplicate_matched_fields" not in lead_columns:
                print("Adding duplicate_matched_fields column to lead table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE lead ADD COLUMN duplicate_matched_fields TEXT"))
                    print("Added duplicate_matched_fields to lead table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding duplicate_matched_fields to lead: {e}", file=sys.stderr, flush=True)
            lead_columns = [col["name"] for col in inspector.get_columns("lead")]
            if "duplicate_detected_at" not in lead_columns:
                print("Adding duplicate_detected_at column to lead table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE lead ADD COLUMN duplicate_detected_at TIMESTAMP"))
                    print("Added duplicate_detected_at to lead table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding duplicate_detected_at to lead: {e}", file=sys.stderr, flush=True)
        
        # Step 1: Add customer_id to Lead table if it doesn't exist
        if has_lead_table:
            lead_columns = [col['name'] for col in inspector.get_columns("lead")]
            if "customer_id" not in lead_columns:
                print("Adding customer_id column to lead table...", file=sys.stderr, flush=True)
                with engine.begin() as conn:
                    conn.execute(text("ALTER TABLE lead ADD COLUMN customer_id INTEGER"))
                print("Added customer_id to lead table", file=sys.stderr, flush=True)
            lead_columns = [col['name'] for col in inspector.get_columns("lead")]
            if "wrong_email_address" not in lead_columns:
                print("Adding wrong_email_address column to lead table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE lead ADD COLUMN wrong_email_address "
                                "BOOLEAN DEFAULT FALSE NOT NULL"
                            )
                        )
                    print("Added wrong_email_address to lead table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding wrong_email_address to lead: {e}", file=sys.stderr, flush=True)

        if has_company_settings_table:
            company_columns = [col["name"] for col in inspector.get_columns("companysettings")]
            if "duplicate_sms_template_id" not in company_columns:
                print("Adding duplicate_sms_template_id column to companysettings table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE companysettings ADD COLUMN duplicate_sms_template_id INTEGER"))
                    print("Added duplicate_sms_template_id to companysettings table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding duplicate_sms_template_id to companysettings: {e}", file=sys.stderr, flush=True)
            company_columns = [col["name"] for col in inspector.get_columns("companysettings")]
            if "duplicate_sms_cooldown_days" not in company_columns:
                print("Adding duplicate_sms_cooldown_days column to companysettings table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE companysettings ADD COLUMN duplicate_sms_cooldown_days INTEGER DEFAULT 7 NOT NULL"
                            )
                        )
                    print("Added duplicate_sms_cooldown_days to companysettings table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding duplicate_sms_cooldown_days to companysettings: {e}", file=sys.stderr, flush=True)
            company_columns = [col["name"] for col in inspector.get_columns("companysettings")]
            if "auto_close_duplicate_leads" not in company_columns:
                print("Adding auto_close_duplicate_leads column to companysettings table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE companysettings ADD COLUMN auto_close_duplicate_leads BOOLEAN DEFAULT TRUE NOT NULL"
                            )
                        )
                    print("Added auto_close_duplicate_leads to companysettings table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding auto_close_duplicate_leads to companysettings: {e}", file=sys.stderr, flush=True)
            if has_company_settings_table or inspector.has_table("companysettings"):
                company_columns = [col["name"] for col in inspector.get_columns("companysettings")]
                review_company_cols = {
                    "review_request_delay_days": "INTEGER DEFAULT 3 NOT NULL",
                    "review_google_url": "VARCHAR(2048)",
                    "review_facebook_url": "VARCHAR(2048)",
                    "review_trustpilot_url": "VARCHAR(2048)",
                    "review_request_customer_outreach_enabled": "BOOLEAN DEFAULT FALSE NOT NULL",
                    "review_request_outreach_channel": "VARCHAR(8) DEFAULT 'sms' NOT NULL",
                    "review_request_sms_template_id": "INTEGER REFERENCES smstemplate(id)",
                    "review_request_email_template_id": "INTEGER REFERENCES emailtemplate(id)",
                    "review_prize_draw_enabled": "BOOLEAN DEFAULT FALSE NOT NULL",
                    "review_prize_draw_title": "VARCHAR(255)",
                    "review_prize_draw_terms": "TEXT",
                    "review_prize_draw_min_platforms": "INTEGER DEFAULT 2 NOT NULL",
                    "review_returning_customer_enabled": "BOOLEAN DEFAULT TRUE NOT NULL",
                    "review_free_gift_title": "VARCHAR(255)",
                    "review_free_gift_terms": "TEXT",
                    "review_returning_sms_template_id": "INTEGER REFERENCES smstemplate(id)",
                    "review_returning_email_template_id": "INTEGER REFERENCES emailtemplate(id)",
                    "review_prize_draw_congratulations_sms_template_id": "INTEGER REFERENCES smstemplate(id)",
                    "review_prize_draw_congratulations_email_template_id": "INTEGER REFERENCES emailtemplate(id)",
                    "review_prize_draw_congratulations_banner_url": "VARCHAR(2048)",
                    "weekly_plan_max_items": "INTEGER DEFAULT 100 NOT NULL",
                    "default_payment_link_url": "VARCHAR(2048)",
                }
                for col_name, col_type in review_company_cols.items():
                    if col_name not in company_columns:
                        try:
                            with engine.begin() as conn:
                                conn.execute(
                                    text(f"ALTER TABLE companysettings ADD COLUMN {col_name} {col_type}")
                                )
                            print(f"Added {col_name} to companysettings", file=sys.stderr, flush=True)
                        except Exception as e:
                            error_str = str(e).lower()
                            if "already exists" not in error_str and "duplicate" not in error_str:
                                print(f"Error adding {col_name} to companysettings: {e}", file=sys.stderr, flush=True)
        
        # Step 2: Migrate existing qualified leads to Customer records
        if has_lead_table and has_customer_table:
            print("Migrating qualified leads to customers...", file=sys.stderr, flush=True)
            with Session(engine) as session:
                from app.models import Customer, Lead, LeadStatus
                from sqlmodel import select
                
                # Get all qualified leads that don't have a customer_id yet
                statement = select(Lead).where(
                    Lead.status == LeadStatus.QUALIFIED,
                    Lead.customer_id.is_(None)
                )
                qualified_leads = session.exec(statement).all()
                
                migrated_count = 0
                for lead in qualified_leads:
                    try:
                        # Check if customer already exists by email or phone
                        customer_statement = select(Customer).where(
                            (Customer.email == lead.email) | (Customer.phone == lead.phone)
                        )
                        existing_customer = session.exec(customer_statement).first()
                        
                        if not existing_customer:
                            # Generate customer number
                            year = date.today().year
                            num_statement = select(Customer).where(Customer.customer_number.like(f"CUST-{year}-%"))
                            existing_customers = session.exec(num_statement).all()
                            numbers = []
                            for cust in existing_customers:
                                try:
                                    num = int(cust.customer_number.split('-')[-1])
                                    numbers.append(num)
                                except (ValueError, IndexError):
                                    continue
                            next_num = max(numbers) + 1 if numbers else 1
                            customer_number = f"CUST-{year}-{next_num:03d}"
                            
                            customer = Customer(
                                customer_number=customer_number,
                                name=lead.name,
                                email=lead.email,
                                phone=lead.phone,
                                postcode=lead.postcode,
                                customer_since=datetime.utcnow()
                            )
                            session.add(customer)
                            session.flush()
                            lead.customer_id = customer.id
                        else:
                            lead.customer_id = existing_customer.id
                        
                        session.add(lead)
                        migrated_count += 1
                    except Exception as e:
                        print(f"Error migrating lead {lead.id}: {e}", file=sys.stderr, flush=True)
                        session.rollback()
                        continue
                
                session.commit()
                print(f"Migrated {migrated_count} qualified leads to customers", file=sys.stderr, flush=True)
        
        # Step 3: Create customers for all leads that have activities or quotes but no customer_id
        if has_lead_table and has_customer_table and (has_activity_table or has_quote_table):
            print("Creating customers for leads with activities/quotes...", file=sys.stderr, flush=True)
            with Session(engine) as session:
                from app.models import Customer, Lead
                from sqlmodel import select
                
                # Use raw SQL to find leads with activities/quotes (since models may have changed)
                if has_activity_table:
                    try:
                        result = session.exec(sql_text("""
                            SELECT DISTINCT lead.id 
                            FROM lead 
                            INNER JOIN activity ON activity.lead_id = lead.id 
                            WHERE lead.customer_id IS NULL
                        """))
                        lead_ids_with_activities = [row[0] for row in result]
                    except Exception as e:
                        print(f"Error finding leads with activities: {e}", file=sys.stderr, flush=True)
                        lead_ids_with_activities = []
                else:
                    lead_ids_with_activities = []
                
                if has_quote_table:
                    try:
                        result = session.exec(sql_text("""
                            SELECT DISTINCT lead.id 
                            FROM lead 
                            INNER JOIN quote ON quote.lead_id = lead.id 
                            WHERE lead.customer_id IS NULL
                        """))
                        lead_ids_with_quotes = [row[0] for row in result]
                    except Exception as e:
                        print(f"Error finding leads with quotes: {e}", file=sys.stderr, flush=True)
                        lead_ids_with_quotes = []
                else:
                    lead_ids_with_quotes = []
                
                all_lead_ids = list(set(lead_ids_with_activities + lead_ids_with_quotes))
                
                if all_lead_ids:
                    statement = select(Lead).where(Lead.id.in_(all_lead_ids))
                    leads_to_migrate = session.exec(statement).all()
                    
                    for lead in leads_to_migrate:
                        try:
                            # Check if customer already exists
                            customer_statement = select(Customer).where(
                                (Customer.email == lead.email) | (Customer.phone == lead.phone)
                            )
                            existing_customer = session.exec(customer_statement).first()
                            
                            if not existing_customer:
                                # Generate customer number
                                year = date.today().year
                                num_statement = select(Customer).where(Customer.customer_number.like(f"CUST-{year}-%"))
                                existing_customers = session.exec(num_statement).all()
                                numbers = []
                                for cust in existing_customers:
                                    try:
                                        num = int(cust.customer_number.split('-')[-1])
                                        numbers.append(num)
                                    except (ValueError, IndexError):
                                        continue
                                next_num = max(numbers) + 1 if numbers else 1
                                customer_number = f"CUST-{year}-{next_num:03d}"
                                
                                customer = Customer(
                                    customer_number=customer_number,
                                    name=lead.name,
                                    email=lead.email,
                                    phone=lead.phone,
                                    postcode=lead.postcode,
                                    customer_since=datetime.utcnow()
                                )
                                session.add(customer)
                                session.flush()
                                lead.customer_id = customer.id
                            else:
                                lead.customer_id = existing_customer.id
                            
                            session.add(lead)
                        except Exception as e:
                            print(f"Error creating customer for lead {lead.id}: {e}", file=sys.stderr, flush=True)
                            session.rollback()
                            continue
                    
                    session.commit()
                    print(f"Created customers for {len(leads_to_migrate)} leads", file=sys.stderr, flush=True)
        
        # Step 4: Migrate Activity table: lead_id -> customer_id
        if has_activity_table:
            activity_columns = [col['name'] for col in inspector.get_columns("activity")]
            has_lead_id = "lead_id" in activity_columns
            has_customer_id = "customer_id" in activity_columns
            
            if has_lead_id:
                print("Migrating Activity table from lead_id to customer_id...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        # Make lead_id nullable first (if it's not already)
                        try:
                            # Check if lead_id has NOT NULL constraint
                            conn.execute(text("""
                                ALTER TABLE activity ALTER COLUMN lead_id DROP NOT NULL
                            """))
                            print("Made lead_id nullable in activity table", file=sys.stderr, flush=True)
                        except Exception as null_error:
                            # Column might already be nullable or constraint doesn't exist
                            if "does not exist" not in str(null_error).lower() and "not found" not in str(null_error).lower():
                                print(f"Note: Could not modify lead_id constraint: {null_error}", file=sys.stderr, flush=True)
                        
                        # Add customer_id column if it doesn't exist
                        if not has_customer_id:
                            try:
                                conn.execute(text("ALTER TABLE activity ADD COLUMN customer_id INTEGER"))
                                print("Added customer_id column to activity table", file=sys.stderr, flush=True)
                            except Exception as col_error:
                                # Column might already exist from SQLModel.create_all()
                                if "already exists" not in str(col_error).lower() and "duplicate" not in str(col_error).lower():
                                    raise
                                print("customer_id column already exists in activity table", file=sys.stderr, flush=True)
                            
                            # Migrate data: for each activity, get customer_id from lead
                            conn.execute(text("""
                                UPDATE activity 
                                SET customer_id = (
                                    SELECT lead.customer_id
                                    FROM lead 
                                    WHERE lead.id = activity.lead_id
                                )
                                WHERE activity.lead_id IS NOT NULL
                                AND EXISTS (SELECT 1 FROM lead WHERE lead.id = activity.lead_id AND lead.customer_id IS NOT NULL)
                            """))
                            print("Migrated existing activity data to customer_id", file=sys.stderr, flush=True)
                except Exception as e:
                    print(f"Error migrating Activity table: {e}", file=sys.stderr, flush=True)
                    import traceback
                    print(traceback.format_exc(), file=sys.stderr, flush=True)

        # Step 4b: Index activity.customer_id (get_last_activity_date, customer timelines)
        if has_activity_table:
            try:
                with engine.begin() as conn:
                    conn.execute(
                        sql_text("CREATE INDEX IF NOT EXISTS ix_activity_customer_id ON activity (customer_id)")
                    )
            except Exception as e:
                err = str(e).lower()
                if "already exists" not in err and "duplicate" not in err:
                    print(f"Warning: could not create ix_activity_customer_id: {e}", file=sys.stderr, flush=True)
            try:
                with engine.begin() as conn:
                    conn.execute(
                        sql_text(
                            "CREATE INDEX IF NOT EXISTS ix_activity_created_by_created_at "
                            "ON activity (created_by_id, created_at)"
                        )
                    )
            except Exception as e:
                err = str(e).lower()
                if "already exists" not in err and "duplicate" not in err:
                    print(
                        f"Warning: could not create ix_activity_created_by_created_at: {e}",
                        file=sys.stderr,
                        flush=True,
                    )

        # Step 5: Migrate Quote table: lead_id -> customer_id
        if has_quote_table:
            quote_columns = [col['name'] for col in inspector.get_columns("quote")]
            has_lead_id = "lead_id" in quote_columns
            has_customer_id = "customer_id" in quote_columns
            
            if has_lead_id:
                print("Migrating Quote table from lead_id to customer_id...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        # Add customer_id column if it doesn't exist
                        if not has_customer_id:
                            try:
                                conn.execute(text("ALTER TABLE quote ADD COLUMN customer_id INTEGER"))
                            except Exception as col_error:
                                # Column might already exist from SQLModel.create_all()
                                if "already exists" not in str(col_error).lower() and "duplicate" not in str(col_error).lower():
                                    raise
                                print("customer_id column already exists in quote table", file=sys.stderr, flush=True)
                        
                        # Migrate data: for each quote, get customer_id from lead
                        conn.execute(text("""
                            UPDATE quote 
                            SET customer_id = (
                                SELECT lead.customer_id
                                FROM lead 
                                WHERE lead.id = quote.lead_id
                            )
                            WHERE quote.lead_id IS NOT NULL
                            AND EXISTS (SELECT 1 FROM lead WHERE lead.id = quote.lead_id AND lead.customer_id IS NOT NULL)
                        """))
                        
                        # Make lead_id nullable to allow quotes without leads
                        try:
                            # PostgreSQL syntax
                            conn.execute(text("ALTER TABLE quote ALTER COLUMN lead_id DROP NOT NULL"))
                            print("Made lead_id nullable in quote table", file=sys.stderr, flush=True)
                        except Exception as alter_error:
                            # Try to get more info about the error
                            error_str = str(alter_error).lower()
                            if "does not exist" not in error_str and "not-null" not in error_str and "constraint" not in error_str:
                                print(f"Warning: Could not make lead_id nullable: {alter_error}", file=sys.stderr, flush=True)
                    print("Migrated Quote table", file=sys.stderr, flush=True)
                except Exception as e:
                    print(f"Error migrating Quote table: {e}", file=sys.stderr, flush=True)
                    import traceback
                    print(traceback.format_exc(), file=sys.stderr, flush=True)
            
            # Add opportunity management columns to quote table if they don't exist
            quote_columns = [col['name'] for col in inspector.get_columns("quote")]
            opportunity_columns = {
                'opportunity_stage': 'VARCHAR(50)',
                'close_probability': 'NUMERIC(5, 2)',
                'expected_close_date': 'TIMESTAMP',
                'next_action': 'TEXT',
                'next_action_due_date': 'TIMESTAMP',
                'loss_reason': 'TEXT',
                'loss_category': 'VARCHAR(50)',
                'owner_id': 'INTEGER'
            }
            
            for col_name, col_type in opportunity_columns.items():
                if col_name not in quote_columns:
                    print(f"Adding {col_name} column to quote table...", file=sys.stderr, flush=True)
                    try:
                        with engine.begin() as conn:
                            if col_name == 'owner_id':
                                # Add foreign key constraint for owner_id (nullable)
                                conn.execute(text(f"ALTER TABLE quote ADD COLUMN {col_name} {col_type} REFERENCES \"user\"(id)"))
                            else:
                                conn.execute(text(f"ALTER TABLE quote ADD COLUMN {col_name} {col_type}"))
                        print(f"Added {col_name} column to quote table", file=sys.stderr, flush=True)
                    except Exception as col_error:
                        error_str = str(col_error).lower()
                        if "already exists" not in error_str and "duplicate" not in error_str:
                            print(f"Warning: Could not add {col_name} column: {col_error}", file=sys.stderr, flush=True)
            
            # Add temperature column to quote table (hot/warm/cold)
            quote_columns = [col['name'] for col in inspector.get_columns("quote")]
            if "temperature" not in quote_columns:
                print("Adding temperature column to quote table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE quote ADD COLUMN temperature VARCHAR(20)"))
                    print("Added temperature column to quote table", file=sys.stderr, flush=True)
                except Exception as col_error:
                    error_str = str(col_error).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Warning: Could not add temperature column: {col_error}", file=sys.stderr, flush=True)

            # Add include_spec_sheets to quote table (product spec sheets in quote PDF)
            quote_columns = [col['name'] for col in inspector.get_columns("quote")]
            if "include_spec_sheets" not in quote_columns:
                print("Adding include_spec_sheets column to quote table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE quote ADD COLUMN include_spec_sheets BOOLEAN DEFAULT TRUE"))
                    print("Added include_spec_sheets column to quote table", file=sys.stderr, flush=True)
                except Exception as col_error:
                    error_str = str(col_error).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Warning: Could not add include_spec_sheets column: {col_error}", file=sys.stderr, flush=True)

            # Add include_available_optional_extras to quote table (optional extras section on customer view/PDF)
            quote_columns = [col['name'] for col in inspector.get_columns("quote")]
            if "include_available_optional_extras" not in quote_columns:
                print("Adding include_available_optional_extras column to quote table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE quote ADD COLUMN include_available_optional_extras BOOLEAN DEFAULT FALSE"))
                    print("Added include_available_optional_extras column to quote table", file=sys.stderr, flush=True)
                except Exception as col_error:
                    error_str = str(col_error).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Warning: Could not add include_available_optional_extras column: {col_error}", file=sys.stderr, flush=True)

            # Add include_delivery_installation_contact_note to quote table
            quote_columns = [col['name'] for col in inspector.get_columns("quote")]
            if "include_delivery_installation_contact_note" not in quote_columns:
                print("Adding include_delivery_installation_contact_note column to quote table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE quote ADD COLUMN include_delivery_installation_contact_note BOOLEAN DEFAULT FALSE"))
                    print("Added include_delivery_installation_contact_note column to quote table", file=sys.stderr, flush=True)
                except Exception as col_error:
                    error_str = str(col_error).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Warning: Could not add include_delivery_installation_contact_note column: {col_error}", file=sys.stderr, flush=True)

            quote_columns = [col['name'] for col in inspector.get_columns("quote")]
            if "fulfillment_method" not in quote_columns:
                print("Adding fulfillment_method column to quote table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE quote ADD COLUMN fulfillment_method VARCHAR(32) DEFAULT 'DELIVERY'"
                            )
                        )
                    print("Added fulfillment_method column to quote table", file=sys.stderr, flush=True)
                except Exception as col_error:
                    error_str = str(col_error).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Warning: Could not add fulfillment_method column: {col_error}", file=sys.stderr, flush=True)

            quote_columns = [col["name"] for col in inspector.get_columns("quote")]
            _quote_delivery_cols = [
                ("use_alternate_delivery_address", "BOOLEAN DEFAULT FALSE"),
                ("delivery_address_line1", "TEXT"),
                ("delivery_address_line2", "TEXT"),
                ("delivery_city", "TEXT"),
                ("delivery_county", "TEXT"),
                ("delivery_postcode", "TEXT"),
                ("delivery_country", "TEXT DEFAULT 'United Kingdom'"),
                ("delivery_location_notes", "TEXT"),
                ("delivery_what3words", "VARCHAR(128)"),
            ]
            for col_name, col_type in _quote_delivery_cols:
                if col_name not in quote_columns:
                    try:
                        with engine.begin() as conn:
                            conn.execute(text(f"ALTER TABLE quote ADD COLUMN {col_name} {col_type}"))
                        print(f"Added {col_name} to quote table", file=sys.stderr, flush=True)
                    except Exception as col_error:
                        error_str = str(col_error).lower()
                        if "already exists" not in error_str and "duplicate" not in error_str:
                            print(f"Warning: Could not add {col_name} to quote: {col_error}", file=sys.stderr, flush=True)
                    quote_columns = [col["name"] for col in inspector.get_columns("quote")]

            # Add lead_id to quote table (quote generated from lead)
            quote_columns = [col['name'] for col in inspector.get_columns("quote")]
            if "lead_id" not in quote_columns:
                print("Adding lead_id column to quote table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE quote ADD COLUMN lead_id INTEGER REFERENCES lead(id)"))
                    print("Added lead_id column to quote table", file=sys.stderr, flush=True)
                except Exception as col_error:
                    error_str = str(col_error).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Warning: Could not add lead_id column: {col_error}", file=sys.stderr, flush=True)
        
        # Step 6: Add trading_name and default_terms_and_conditions to CompanySettings table
        has_company_settings = inspector.has_table("companysettings")
        if has_company_settings:
            company_columns = [col['name'] for col in inspector.get_columns("companysettings")]
            if "trading_name" not in company_columns:
                print("Adding trading_name column to companysettings table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text('ALTER TABLE companysettings ADD COLUMN trading_name VARCHAR(255)'))
                    print("Added trading_name column to companysettings table", file=sys.stderr, flush=True)
                except Exception as e:
                    print(f"Error adding trading_name column: {e}", file=sys.stderr, flush=True)
                    import traceback
                    print(traceback.format_exc(), file=sys.stderr, flush=True)
            
            if "default_terms_and_conditions" not in company_columns:
                print("Adding default_terms_and_conditions column to companysettings table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text('ALTER TABLE companysettings ADD COLUMN default_terms_and_conditions TEXT'))
                    print("Added default_terms_and_conditions column to companysettings table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding default_terms_and_conditions column: {e}", file=sys.stderr, flush=True)
                        import traceback
                        print(traceback.format_exc(), file=sys.stderr, flush=True)

            # Append aftercare points (twisting top doors, timber splits/cracks) once.
            _timber_anchor = "Natural timber characteristics (knots, cracks, colour variation) are normal."
            _timber_marker = "Top doors can twist as timber expands and contracts with moisture."
            _timber_addition = (
                "Small splits and cracks in timber, and holes where knots shrink and fall out, are normal. "
                "They do not affect the structure of the building and are not a fault. They can be filled with a suitable flexible wood filler.\n"
                "Top doors can twist as timber expands and contracts with moisture. This is natural movement, not a manufacturing fault, and door adjustment is part of normal aftercare."
            )
            try:
                with engine.begin() as conn:
                    rows = conn.execute(
                        text("SELECT id, default_terms_and_conditions FROM companysettings")
                    ).fetchall()
                    for row in rows:
                        current = row.default_terms_and_conditions or ""
                        if _timber_anchor in current and _timber_marker not in current:
                            updated = current.replace(
                                _timber_anchor,
                                _timber_anchor + "\n" + _timber_addition,
                                1,
                            )
                            conn.execute(
                                text(
                                    "UPDATE companysettings SET default_terms_and_conditions = :terms WHERE id = :id"
                                ),
                                {"terms": updated, "id": row.id},
                            )
                            print(
                                f"Added timber aftercare points to companysettings {row.id} default terms",
                                file=sys.stderr,
                                flush=True,
                            )
            except Exception as terms_error:
                print(
                    f"Warning: could not update default terms with timber aftercare points: {terms_error}",
                    file=sys.stderr,
                    flush=True,
                )

            company_columns = [col['name'] for col in inspector.get_columns("companysettings")]
            if "email_disclaimer" not in company_columns:
                print("Adding email_disclaimer column to companysettings table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text('ALTER TABLE companysettings ADD COLUMN email_disclaimer TEXT'))
                    print("Added email_disclaimer column to companysettings table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding email_disclaimer column: {e}", file=sys.stderr, flush=True)

            company_columns = [col['name'] for col in inspector.get_columns("companysettings")]
            if "default_email_signature" not in company_columns:
                print("Adding default_email_signature column to companysettings table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text('ALTER TABLE companysettings ADD COLUMN default_email_signature TEXT'))
                    print("Added default_email_signature column to companysettings table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding default_email_signature column: {e}", file=sys.stderr, flush=True)

            if "hourly_install_rate" not in company_columns:
                print("Adding hourly_install_rate column to companysettings table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text('ALTER TABLE companysettings ADD COLUMN hourly_install_rate NUMERIC(10, 2)'))
                    print("Added hourly_install_rate column to companysettings table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding hourly_install_rate column: {e}", file=sys.stderr, flush=True)
            
            # Installation lead time (amendable by production, visible to sales on dashboard)
            company_columns = [col['name'] for col in inspector.get_columns("companysettings")]
            if "installation_lead_time" not in company_columns:
                print("Adding installation_lead_time column to companysettings table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text('ALTER TABLE companysettings ADD COLUMN installation_lead_time VARCHAR(20)'))
                    print("Added installation_lead_time column to companysettings table", file=sys.stderr, flush=True)
                except Exception as col_error:
                    error_str = str(col_error).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Warning: Could not add installation_lead_time column: {col_error}", file=sys.stderr, flush=True)

            # Per-product-type installation lead times (same enum storage as installation_lead_time)
            for col_name in (
                "installation_lead_time_stables",
                "installation_lead_time_sheds",
                "installation_lead_time_cabins",
            ):
                company_columns = [col["name"] for col in inspector.get_columns("companysettings")]
                if col_name not in company_columns:
                    print(f"Adding {col_name} column to companysettings table...", file=sys.stderr, flush=True)
                    try:
                        with engine.begin() as conn:
                            conn.execute(
                                text(f"ALTER TABLE companysettings ADD COLUMN {col_name} VARCHAR(20)")
                            )
                        print(f"Added {col_name} column to companysettings table", file=sys.stderr, flush=True)
                    except Exception as col_error:
                        error_str = str(col_error).lower()
                        if "already exists" not in error_str and "duplicate" not in error_str:
                            print(
                                f"Warning: Could not add {col_name} column: {col_error}",
                                file=sys.stderr,
                                flush=True,
                            )
            # Backfill per-type from legacy when all three are still null
            try:
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            """
                            UPDATE companysettings SET
                                installation_lead_time_stables = installation_lead_time,
                                installation_lead_time_sheds = installation_lead_time,
                                installation_lead_time_cabins = installation_lead_time
                            WHERE installation_lead_time IS NOT NULL
                              AND installation_lead_time_stables IS NULL
                              AND installation_lead_time_sheds IS NULL
                              AND installation_lead_time_cabins IS NULL
                            """
                        )
                    )
            except Exception as bf_err:
                print(
                    f"Warning: installation lead time per-type backfill skipped: {bf_err}",
                    file=sys.stderr,
                    flush=True,
                )

            # Logo URL (uploaded image URL for quote PDFs)
            company_columns = [col['name'] for col in inspector.get_columns("companysettings")]
            if "logo_url" not in company_columns:
                print("Adding logo_url column to companysettings table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text('ALTER TABLE companysettings ADD COLUMN logo_url VARCHAR(2048)'))
                    print("Added logo_url column to companysettings table", file=sys.stderr, flush=True)
                except Exception as col_error:
                    error_str = str(col_error).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Warning: Could not add logo_url column: {col_error}", file=sys.stderr, flush=True)

            # Footer logo URL (separate logo for PDF footer)
            company_columns = [col['name'] for col in inspector.get_columns("companysettings")]
            if "footer_logo_url" not in company_columns:
                print("Adding footer_logo_url column to companysettings table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text('ALTER TABLE companysettings ADD COLUMN footer_logo_url VARCHAR(2048)'))
                    print("Added footer_logo_url column to companysettings table", file=sys.stderr, flush=True)
                except Exception as col_error:
                    error_str = str(col_error).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Warning: Could not add footer_logo_url column: {col_error}", file=sys.stderr, flush=True)

            # Bank details (quote/invoice PDFs)
            for col_name, col_sql in [
                ("bank_name", "VARCHAR(255)"),
                ("bank_account_name", "VARCHAR(255)"),
                ("account_number", "VARCHAR(50)"),
                ("sort_code", "VARCHAR(20)"),
            ]:
                company_columns = [col['name'] for col in inspector.get_columns("companysettings")]
                if col_name not in company_columns:
                    print(f"Adding {col_name} column to companysettings table...", file=sys.stderr, flush=True)
                    try:
                        with engine.begin() as conn:
                            conn.execute(text(f'ALTER TABLE companysettings ADD COLUMN {col_name} {col_sql}'))
                        print(f"Added {col_name} column to companysettings table", file=sys.stderr, flush=True)
                    except Exception as e:
                        error_str = str(e).lower()
                        if "already exists" not in error_str and "duplicate" not in error_str:
                            print(f"Error adding {col_name} column: {e}", file=sys.stderr, flush=True)

            # Widen encrypted bank detail columns (Fernet ciphertext exceeds original VARCHAR limits)
            for col_name, col_sql in [
                ("account_number", "VARCHAR(255)"),
                ("sort_code", "VARCHAR(255)"),
            ]:
                company_columns = [col['name'] for col in inspector.get_columns("companysettings")]
                if col_name in company_columns:
                    try:
                        with engine.begin() as conn:
                            conn.execute(
                                text(f'ALTER TABLE companysettings ALTER COLUMN {col_name} TYPE {col_sql}')
                            )
                        print(f"Widened {col_name} column on companysettings table", file=sys.stderr, flush=True)
                    except Exception as e:
                        error_str = str(e).lower()
                        if "already" not in error_str and "duplicate" not in error_str:
                            print(
                                f"Note: could not widen {col_name} (may already be correct type): {e}",
                                file=sys.stderr,
                                flush=True,
                            )

            # Installation & travel (mileage, overnight, 2-man team) + install quote margin + product import gross margin
            for col_name, col_sql in [
                ("distance_before_overnight_miles", "NUMERIC(10, 2)"),
                ("cost_per_mile", "NUMERIC(10, 2)"),
                ("hotel_allowance_per_night", "NUMERIC(10, 2)"),
                ("meal_allowance_per_day", "NUMERIC(10, 2)"),
                ("average_speed_mph", "NUMERIC(5, 2)"),
                ("install_quote_margin_pct", "NUMERIC(5, 2) DEFAULT 30"),
                ("product_import_gross_margin_pct", "NUMERIC(5, 2)"),
            ]:
                company_columns = [col['name'] for col in inspector.get_columns("companysettings")]
                if col_name not in company_columns:
                    print(f"Adding {col_name} column to companysettings table...", file=sys.stderr, flush=True)
                    try:
                        with engine.begin() as conn:
                            conn.execute(text(f'ALTER TABLE companysettings ADD COLUMN {col_name} {col_sql}'))
                        print(f"Added {col_name} column to companysettings table", file=sys.stderr, flush=True)
                    except Exception as e:
                        error_str = str(e).lower()
                        if "already exists" not in error_str and "duplicate" not in error_str:
                            print(f"Error adding {col_name} column: {e}", file=sys.stderr, flush=True)

            # Quote requirements: require engagement proof before quoting (toggle)
            company_columns = [col['name'] for col in inspector.get_columns("companysettings")]
            if "require_engagement_proof" not in company_columns:
                print("Adding require_engagement_proof column to companysettings table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text('ALTER TABLE companysettings ADD COLUMN require_engagement_proof BOOLEAN DEFAULT FALSE'))
                    print("Added require_engagement_proof column to companysettings table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding require_engagement_proof column: {e}", file=sys.stderr, flush=True)

            # SMS bot settings for out-of-hours assistant
            for col_name, col_sql in [
                ("sms_bot_mode", "VARCHAR(10) DEFAULT 'OFF'"),
                ("sms_bot_timezone", "VARCHAR(100) DEFAULT 'Europe/London'"),
                ("sms_bot_business_hours_json", "TEXT"),
                ("sms_bot_fallback_message", "TEXT"),
                ("sms_bot_max_replies_per_thread", "INTEGER DEFAULT 3"),
                ("sms_bot_pause_minutes_after_handover", "INTEGER DEFAULT 720"),
                ("sms_bot_system_instructions", "TEXT"),
            ]:
                company_columns = [col['name'] for col in inspector.get_columns("companysettings")]
                if col_name not in company_columns:
                    print(f"Adding {col_name} column to companysettings table...", file=sys.stderr, flush=True)
                    try:
                        with engine.begin() as conn:
                            conn.execute(text(f'ALTER TABLE companysettings ADD COLUMN {col_name} {col_sql}'))
                        print(f"Added {col_name} column to companysettings table", file=sys.stderr, flush=True)
                    except Exception as e:
                        error_str = str(e).lower()
                        if "already exists" not in error_str and "duplicate" not in error_str:
                            print(f"Error adding {col_name} column: {e}", file=sys.stderr, flush=True)

        # Step 7: Add is_active and email settings columns to User table
        has_user_table = inspector.has_table("user")
        if has_user_table:
            user_columns = [col['name'] for col in inspector.get_columns("user")]
            if "is_active" not in user_columns:
                print("Adding is_active column to user table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text('ALTER TABLE "user" ADD COLUMN is_active BOOLEAN DEFAULT TRUE'))
                    print("Added is_active column to user table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding is_active column: {e}", file=sys.stderr, flush=True)
            user_columns = [col['name'] for col in inspector.get_columns("user")]
            email_settings_columns = [
                "smtp_host", "smtp_port", "smtp_user", "smtp_password", "smtp_use_tls",
                "smtp_from_email", "smtp_from_name", "imap_host", "imap_port", "imap_user",
                "imap_password", "imap_use_ssl", "email_signature", "email_test_mode", "updated_at"
            ]
            
            columns_to_add = [col for col in email_settings_columns if col not in user_columns]
            
            if columns_to_add:
                print("Adding email settings columns to user table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        for col in columns_to_add:
                            try:
                                if col == "smtp_port" or col == "imap_port":
                                    conn.execute(text(f'ALTER TABLE "user" ADD COLUMN {col} INTEGER'))
                                elif col == "smtp_use_tls" or col == "imap_use_ssl" or col == "email_test_mode":
                                    conn.execute(text(f'ALTER TABLE "user" ADD COLUMN {col} BOOLEAN DEFAULT FALSE'))
                                elif col == "updated_at":
                                    conn.execute(text(f'ALTER TABLE "user" ADD COLUMN {col} TIMESTAMP DEFAULT CURRENT_TIMESTAMP'))
                                elif col == "email_signature":
                                    conn.execute(text(f'ALTER TABLE "user" ADD COLUMN {col} TEXT'))
                                else:
                                    conn.execute(text(f'ALTER TABLE "user" ADD COLUMN {col} VARCHAR(255)'))
                                print(f"Added {col} column to user table", file=sys.stderr, flush=True)
                            except Exception as col_error:
                                # Column might already exist
                                if "already exists" not in str(col_error).lower() and "duplicate" not in str(col_error).lower():
                                    print(f"Error adding {col}: {col_error}", file=sys.stderr, flush=True)
                    print("Email settings columns migration completed", file=sys.stderr, flush=True)
                except Exception as e:
                    print(f"Error migrating user email settings columns: {e}", file=sys.stderr, flush=True)
                    import traceback
                    print(traceback.format_exc(), file=sys.stderr, flush=True)
        
        # Step 8: Add deposit_amount and balance_amount to Quote table
        if has_quote_table:
            quote_columns = [col['name'] for col in inspector.get_columns("quote")]
            if "deposit_amount" not in quote_columns:
                print("Adding deposit_amount and balance_amount columns to quote table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text('ALTER TABLE quote ADD COLUMN deposit_amount NUMERIC(10, 2) DEFAULT 0'))
                        conn.execute(text('ALTER TABLE quote ADD COLUMN balance_amount NUMERIC(10, 2) DEFAULT 0'))
                        
                        # Calculate and set deposit/balance for existing quotes (50% default)
                        conn.execute(text("""
                            UPDATE quote 
                            SET deposit_amount = total_amount * 0.5,
                                balance_amount = total_amount * 0.5
                            WHERE deposit_amount = 0 AND balance_amount = 0
                        """))
                        print("Added deposit_amount and balance_amount columns to quote table", file=sys.stderr, flush=True)
                except Exception as e:
                    print(f"Error adding deposit/balance columns: {e}", file=sys.stderr, flush=True)
                    import traceback
                    print(traceback.format_exc(), file=sys.stderr, flush=True)
        
        # Step 8b: Add view_token and open_count to QuoteEmail table
        has_quoteemail_table = inspector.has_table("quoteemail")
        if has_quoteemail_table:
            quoteemail_columns = [col["name"] for col in inspector.get_columns("quoteemail")]
            if "view_token" not in quoteemail_columns:
                print("Adding view_token column to quoteemail table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE quoteemail ADD COLUMN view_token VARCHAR(255)"))
                        conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_quoteemail_view_token ON quoteemail (view_token) WHERE view_token IS NOT NULL"))
                    print("Added view_token column to quoteemail table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding view_token to quoteemail: {e}", file=sys.stderr, flush=True)
            if "open_count" not in quoteemail_columns:
                print("Adding open_count column to quoteemail table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE quoteemail ADD COLUMN open_count INTEGER DEFAULT 0"))
                    print("Added open_count column to quoteemail table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding open_count to quoteemail: {e}", file=sys.stderr, flush=True)
            if "include_available_extras" not in quoteemail_columns:
                print("Adding include_available_extras column to quoteemail table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE quoteemail ADD COLUMN include_available_extras BOOLEAN DEFAULT FALSE"))
                    print("Added include_available_extras column to quoteemail table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding include_available_extras to quoteemail: {e}", file=sys.stderr, flush=True)
        
        # Step 8c: Add last_viewed_at to quote table
        if has_quote_table:
            quote_columns = [col["name"] for col in inspector.get_columns("quote")]
            if "last_viewed_at" not in quote_columns:
                print("Adding last_viewed_at column to quote table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE quote ADD COLUMN last_viewed_at TIMESTAMP"))
                    print("Added last_viewed_at column to quote table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding last_viewed_at to quote: {e}", file=sys.stderr, flush=True)
        
        # Step 8d: Migrate deposit/balance from ex VAT to inc VAT (one-time data migration)
        try:
            with engine.begin() as conn:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS applied_data_migrations (
                        migration_name VARCHAR(255) PRIMARY KEY,
                        applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """))
            with engine.connect() as conn:
                result = conn.execute(text(
                    "SELECT 1 FROM applied_data_migrations WHERE migration_name = 'deposit_balance_inc_vat'"
                ))
                if result.fetchone() is None:
                    print("Migrating deposit/balance from ex VAT to inc VAT...", file=sys.stderr, flush=True)
                    with engine.begin() as mig_conn:
                        mig_conn.execute(text("""
                            UPDATE quote
                            SET deposit_amount = ROUND(deposit_amount * 1.2, 2),
                                balance_amount = ROUND(balance_amount * 1.2, 2)
                        """))
                        if inspector.has_table("customer_order"):
                            mig_conn.execute(text("""
                                UPDATE customer_order
                                SET deposit_amount = ROUND(deposit_amount * 1.2, 2),
                                    balance_amount = ROUND(balance_amount * 1.2, 2)
                            """))
                        mig_conn.execute(text(
                            "INSERT INTO applied_data_migrations (migration_name) VALUES ('deposit_balance_inc_vat')"
                        ))
                    print("Deposit/balance inc VAT migration completed", file=sys.stderr, flush=True)
        except Exception as e:
            error_str = str(e).lower()
            if "already exists" not in error_str and "duplicate" not in error_str:
                print(f"Error in deposit/balance inc VAT migration: {e}", file=sys.stderr, flush=True)
                import traceback
                print(traceback.format_exc(), file=sys.stderr, flush=True)

        # Step 8e: (Rolled back) Had migrated WEBSITE -> CS WEBSITE; reverted in 8f for backward compat.
        # Step 8f: Revert CS WEBSITE back to WEBSITE (keep WEBSITE in enum for backward compat with existing data)
        try:
            with engine.connect() as conn:
                result = conn.execute(text(
                    "SELECT 1 FROM applied_data_migrations WHERE migration_name = 'lead_source_revert_cs_to_website'"
                ))
                if result.fetchone() is None:
                    print("Reverting CS WEBSITE lead source to WEBSITE...", file=sys.stderr, flush=True)
                    with engine.begin() as mig_conn:
                        mig_conn.execute(text(
                            "UPDATE lead SET lead_source = 'WEBSITE' WHERE lead_source = 'CS WEBSITE'"
                        ))
                        mig_conn.execute(text(
                            "INSERT INTO applied_data_migrations (migration_name) VALUES ('lead_source_revert_cs_to_website')"
                        ))
                    print("Lead source revert completed", file=sys.stderr, flush=True)
        except Exception as e:
            error_str = str(e).lower()
            if "already exists" not in error_str and "duplicate" not in error_str:
                print(f"Error in lead source revert migration: {e}", file=sys.stderr, flush=True)

        # Step 8g: Move Ninox from lead_source to customer.source_system
        try:
            with engine.connect() as conn:
                result = conn.execute(text(
                    "SELECT 1 FROM applied_data_migrations WHERE migration_name = 'ninox_to_customer_source_system'"
                ))
                if result.fetchone() is None:
                    print("Migrating NINOX lead sources to customer.source_system...", file=sys.stderr, flush=True)
                    with engine.begin() as mig_conn:
                        # Mark customers of NINOX leads (do not overwrite TEST or other values)
                        mig_conn.execute(text("""
                            UPDATE customer
                            SET source_system = 'Ninox'
                            WHERE id IN (
                                SELECT DISTINCT customer_id FROM lead
                                WHERE lead_source = 'NINOX' AND customer_id IS NOT NULL
                            )
                            AND (source_system IS NULL OR source_system = '')
                        """))
                        mig_conn.execute(text(
                            "UPDATE lead SET lead_source = 'UNKNOWN' WHERE lead_source = 'NINOX'"
                        ))
                        mig_conn.execute(text(
                            "INSERT INTO applied_data_migrations (migration_name) VALUES ('ninox_to_customer_source_system')"
                        ))
                    print("Ninox source_system migration completed", file=sys.stderr, flush=True)
        except Exception as e:
            error_str = str(e).lower()
            if "already exists" not in error_str and "duplicate" not in error_str:
                print(f"Error in ninox source_system migration: {e}", file=sys.stderr, flush=True)
        
        # Step 9: Create Reminder and ReminderRule tables + seed default rules
        has_reminder_table = inspector.has_table("reminder")
        has_reminder_rule_table = inspector.has_table("reminderrule")

        # Step 9b: Migrate reminderrule.threshold_days -> threshold_hours (existing DBs store days; multiply by 24)
        if has_reminder_rule_table or inspector.has_table("reminderrule"):
            try:
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            """
                            CREATE TABLE IF NOT EXISTS applied_data_migrations (
                                migration_name VARCHAR(255) PRIMARY KEY,
                                applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                            )
                            """
                        )
                    )
                rr_cols = {c["name"] for c in inspector.get_columns("reminderrule")}
                with engine.connect() as conn:
                    already = conn.execute(
                        text(
                            "SELECT 1 FROM applied_data_migrations "
                            "WHERE migration_name = 'reminderrule_threshold_days_to_hours'"
                        )
                    ).fetchone()
                if not already:
                    dialect = getattr(engine.dialect, "name", "")
                    if "threshold_days" in rr_cols and "threshold_hours" not in rr_cols:
                        with engine.begin() as conn:
                            conn.execute(
                                text("ALTER TABLE reminderrule RENAME COLUMN threshold_days TO threshold_hours")
                            )
                            conn.execute(
                                text(
                                    "UPDATE reminderrule SET threshold_hours = COALESCE(threshold_hours, 0) * 24"
                                )
                            )
                            conn.execute(
                                text(
                                    "INSERT INTO applied_data_migrations (migration_name) "
                                    "VALUES ('reminderrule_threshold_days_to_hours')"
                                )
                            )
                        print(
                            "Migrated reminderrule.threshold_days to threshold_hours",
                            file=sys.stderr,
                            flush=True,
                        )
                    elif "threshold_days" in rr_cols and "threshold_hours" in rr_cols:
                        with engine.begin() as conn:
                            conn.execute(
                                text(
                                    "UPDATE reminderrule SET threshold_hours = COALESCE(threshold_days, 0) * 24"
                                )
                            )
                            if dialect == "postgresql":
                                conn.execute(text("ALTER TABLE reminderrule DROP COLUMN threshold_days"))
                            else:
                                try:
                                    conn.execute(text("ALTER TABLE reminderrule DROP COLUMN threshold_days"))
                                except Exception as drop_e:
                                    print(
                                        f"Could not DROP threshold_days from reminderrule: {drop_e}",
                                        file=sys.stderr,
                                        flush=True,
                                    )
                            conn.execute(
                                text(
                                    "INSERT INTO applied_data_migrations (migration_name) "
                                    "VALUES ('reminderrule_threshold_days_to_hours')"
                                )
                            )
                        print(
                            "Migrated reminderrule (dual column) to threshold_hours only",
                            file=sys.stderr,
                            flush=True,
                        )
                    elif "threshold_hours" in rr_cols:
                        with engine.begin() as conn:
                            conn.execute(
                                text(
                                    "INSERT INTO applied_data_migrations (migration_name) "
                                    "VALUES ('reminderrule_threshold_days_to_hours')"
                                )
                            )
                    elif (
                        "threshold_minutes" in rr_cols
                        and "threshold_hours" not in rr_cols
                        and "threshold_days" not in rr_cols
                    ):
                        # ORM created reminderrule with threshold_minutes only (skipped legacy day columns)
                        with engine.begin() as conn:
                            conn.execute(
                                text(
                                    "INSERT INTO applied_data_migrations (migration_name) "
                                    "VALUES ('reminderrule_threshold_days_to_hours')"
                                )
                            )
            except Exception as e:
                error_str = str(e).lower()
                if "already exists" not in error_str and "duplicate" not in error_str:
                    print(
                        f"Error migrating reminderrule threshold to hours: {e}",
                        file=sys.stderr,
                        flush=True,
                    )
                    import traceback

                    print(traceback.format_exc(), file=sys.stderr, flush=True)

        # Step 9c: Migrate reminderrule.threshold_hours -> threshold_minutes (values were hours; multiply by 60)
        if has_reminder_rule_table or inspector.has_table("reminderrule"):
            try:
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            """
                            CREATE TABLE IF NOT EXISTS applied_data_migrations (
                                migration_name VARCHAR(255) PRIMARY KEY,
                                applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                            )
                            """
                        )
                    )
                insp_m = inspect(engine)
                rr_cols_m = {c["name"] for c in insp_m.get_columns("reminderrule")}
                with engine.connect() as conn:
                    already_m = conn.execute(
                        text(
                            "SELECT 1 FROM applied_data_migrations "
                            "WHERE migration_name = 'reminderrule_threshold_hours_to_minutes'"
                        )
                    ).fetchone()
                if not already_m:
                    dialect_m = getattr(engine.dialect, "name", "")
                    if "threshold_hours" in rr_cols_m and "threshold_minutes" not in rr_cols_m:
                        with engine.begin() as conn:
                            conn.execute(
                                text(
                                    "ALTER TABLE reminderrule RENAME COLUMN threshold_hours TO threshold_minutes"
                                )
                            )
                            conn.execute(
                                text(
                                    "UPDATE reminderrule SET threshold_minutes = COALESCE(threshold_minutes, 0) * 60"
                                )
                            )
                            conn.execute(
                                text(
                                    "INSERT INTO applied_data_migrations (migration_name) "
                                    "VALUES ('reminderrule_threshold_hours_to_minutes')"
                                )
                            )
                        print(
                            "Migrated reminderrule.threshold_hours to threshold_minutes",
                            file=sys.stderr,
                            flush=True,
                        )
                    elif "threshold_hours" in rr_cols_m and "threshold_minutes" in rr_cols_m:
                        with engine.begin() as conn:
                            conn.execute(
                                text(
                                    "UPDATE reminderrule SET threshold_minutes = COALESCE(threshold_hours, 0) * 60"
                                )
                            )
                            if dialect_m == "postgresql":
                                conn.execute(text("ALTER TABLE reminderrule DROP COLUMN threshold_hours"))
                            else:
                                try:
                                    conn.execute(text("ALTER TABLE reminderrule DROP COLUMN threshold_hours"))
                                except Exception as drop_e:
                                    print(
                                        f"Could not DROP threshold_hours from reminderrule: {drop_e}",
                                        file=sys.stderr,
                                        flush=True,
                                    )
                            conn.execute(
                                text(
                                    "INSERT INTO applied_data_migrations (migration_name) "
                                    "VALUES ('reminderrule_threshold_hours_to_minutes')"
                                )
                            )
                        print(
                            "Migrated reminderrule (dual column) to threshold_minutes only",
                            file=sys.stderr,
                            flush=True,
                        )
                    elif "threshold_minutes" in rr_cols_m:
                        with engine.begin() as conn:
                            conn.execute(
                                text(
                                    "INSERT INTO applied_data_migrations (migration_name) "
                                    "VALUES ('reminderrule_threshold_hours_to_minutes')"
                                )
                            )
            except Exception as e:
                error_str = str(e).lower()
                if "already exists" not in error_str and "duplicate" not in error_str:
                    print(
                        f"Error migrating reminderrule threshold to minutes: {e}",
                        file=sys.stderr,
                        flush=True,
                    )
                    import traceback

                    print(traceback.format_exc(), file=sys.stderr, flush=True)
        
        if has_reminder_rule_table or inspector.has_table("reminderrule"):
            try:
                with Session(engine) as session:
                    backfill_default_reminder_rules(session)
                    cleanup_pre_qualify_stale_reminders(session)
            except Exception as e:
                print(f"Error backfilling default reminder rules: {e}", file=sys.stderr, flush=True)
                import traceback
                print(traceback.format_exc(), file=sys.stderr, flush=True)

        if has_company_settings_table or inspector.has_table("companysettings"):
            try:
                with Session(engine) as session:
                    backfill_review_request_templates(session)
                    backfill_returning_review_request_templates(session)
                    backfill_prize_draw_congratulations_templates(session)
            except Exception as e:
                print(f"Error backfilling review request templates: {e}", file=sys.stderr, flush=True)
        
        # Step 9a: Extend suggestedaction enum with PHONE_CALL if missing (before reminder seeding)
        if has_reminder_rule_table or inspector.has_table("reminderrule"):
            try:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TYPE suggestedaction ADD VALUE IF NOT EXISTS 'PHONE_CALL'"))
                print("Added suggestedaction enum value: PHONE_CALL", file=sys.stderr, flush=True)
            except Exception as e:
                error_str = str(e).lower()
                if "already exists" not in error_str:
                    print(f"Warning: could not add suggestedaction value PHONE_CALL: {e}", file=sys.stderr, flush=True)
        
        # Step 9c: Extend remindertype enum with QUOTE_NOT_OPENED and QUOTE_OPENED_NO_REPLY (if reminder table exists)
        if has_reminder_table or inspector.has_table("reminder"):
            for enum_value in ("QUOTE_NOT_OPENED", "QUOTE_OPENED_NO_REPLY"):
                try:
                    with engine.begin() as conn:
                        conn.execute(text(f"ALTER TYPE remindertype ADD VALUE IF NOT EXISTS '{enum_value}'"))
                    print(f"Added remindertype enum value: {enum_value}", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str:
                        print(f"Warning: could not add remindertype value {enum_value}: {e}", file=sys.stderr, flush=True)
        
        # Step 9d: USER_TASK reminders — enum value + due_date + created_by_id
        if has_reminder_table or inspector.has_table("reminder"):
            try:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TYPE remindertype ADD VALUE IF NOT EXISTS 'USER_TASK'"))
                print("Added remindertype enum value: USER_TASK", file=sys.stderr, flush=True)
            except Exception as e:
                error_str = str(e).lower()
                if "already exists" not in error_str:
                    print(f"Warning: could not add remindertype value USER_TASK: {e}", file=sys.stderr, flush=True)
            reminder_columns = [col["name"] for col in inspector.get_columns("reminder")]
            if "due_date" not in reminder_columns:
                print("Adding due_date column to reminder table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE reminder ADD COLUMN due_date DATE"))
                    print("Added due_date column to reminder table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Warning: could not add due_date to reminder: {e}", file=sys.stderr, flush=True)
            reminder_columns = [col["name"] for col in inspector.get_columns("reminder")]
            if "created_by_id" not in reminder_columns:
                print("Adding created_by_id column to reminder table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text('ALTER TABLE reminder ADD COLUMN created_by_id INTEGER REFERENCES "user"(id)'))
                    print("Added created_by_id column to reminder table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Warning: could not add created_by_id to reminder: {e}", file=sys.stderr, flush=True)
            reminder_columns = [col["name"] for col in inspector.get_columns("reminder")]
            if "resolution_notes" not in reminder_columns:
                print("Adding resolution_notes column to reminder table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE reminder ADD COLUMN resolution_notes TEXT"))
                    print("Added resolution_notes column to reminder table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Warning: could not add resolution_notes to reminder: {e}", file=sys.stderr, flush=True)
            reminder_columns = [col["name"] for col in inspector.get_columns("reminder")]
            if "acknowledged_at" not in reminder_columns:
                print("Adding acknowledged_at column to reminder table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE reminder ADD COLUMN acknowledged_at TIMESTAMP"))
                    print("Added acknowledged_at column to reminder table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Warning: could not add acknowledged_at to reminder: {e}", file=sys.stderr, flush=True)
        
        # Step 9f: Partial index for active reminder lists and stale-summary style filters
        if has_reminder_table or inspector.has_table("reminder"):
            try:
                with engine.begin() as conn:
                    conn.execute(
                        sql_text(
                            "CREATE INDEX IF NOT EXISTS ix_reminder_active_list "
                            "ON reminder (assigned_to_id, reminder_type, priority) "
                            "WHERE dismissed_at IS NULL AND acted_upon_at IS NULL"
                        )
                    )
            except Exception as e:
                err = str(e).lower()
                if "already exists" not in err and "duplicate" not in err:
                    print(f"Warning: could not create ix_reminder_active_list: {e}", file=sys.stderr, flush=True)

        # Step 10: Add installation_hours to Product table
        has_product_table = inspector.has_table("product")
        if has_product_table:
            product_columns = [col['name'] for col in inspector.get_columns("product")]
            if "installation_hours" not in product_columns:
                print("Adding installation_hours column to product table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE product ADD COLUMN installation_hours NUMERIC(10, 2)"))
                    print("Added installation_hours column to product table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding installation_hours column: {e}", file=sys.stderr, flush=True)
            if "boxes_per_product" not in product_columns:
                print("Adding boxes_per_product column to product table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE product ADD COLUMN boxes_per_product INTEGER"))
                    print("Added boxes_per_product column to product table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding boxes_per_product column: {e}", file=sys.stderr, flush=True)
            if "production_product_id" not in product_columns:
                print("Adding production_product_id column to product table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE product ADD COLUMN production_product_id INTEGER"))
                        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_product_production_product_id ON product (production_product_id)"))
                    print("Added production_product_id column to product table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding production_product_id column: {e}", file=sys.stderr, flush=True)
            product_columns = [col["name"] for col in inspector.get_columns("product")]
            if "production_pushed_at" not in product_columns:
                print("Adding production_pushed_at column to product table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE product ADD COLUMN production_pushed_at TIMESTAMP"))
                        conn.execute(
                            text(
                                "UPDATE product SET production_pushed_at = updated_at "
                                "WHERE production_product_id IS NOT NULL AND production_pushed_at IS NULL"
                            )
                        )
                    print("Added production_pushed_at column to product table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding production_pushed_at column: {e}", file=sys.stderr, flush=True)
            product_columns = [col["name"] for col in inspector.get_columns("product")]
            if "allow_trade_dealer_sale" not in product_columns:
                print("Adding allow_trade_dealer_sale column to product table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text("ALTER TABLE product ADD COLUMN allow_trade_dealer_sale BOOLEAN DEFAULT FALSE")
                        )
                    print("Added allow_trade_dealer_sale column to product table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(
                            f"Error adding allow_trade_dealer_sale column: {e}",
                            file=sys.stderr,
                            flush=True,
                        )

            # Product spec sheet fields: size, height, floor_plan_url, width, length
            for col_name, col_sql in [
                ("size", "VARCHAR(100)"),
                ("height", "VARCHAR(100)"),
                ("floor_plan_url", "VARCHAR(2048)"),
                ("width", "NUMERIC(10, 2)"),
                ("length", "NUMERIC(10, 2)"),
                ("configurator_width", "NUMERIC(10, 2)"),
                ("configurator_length", "NUMERIC(10, 2)"),
                ("configurator_front_face", "VARCHAR(16)"),
                ("configurator_connection_profile", "VARCHAR(32)"),
            ]:
                product_columns = [col["name"] for col in inspector.get_columns("product")]
                if col_name not in product_columns:
                    print(f"Adding {col_name} column to product table...", file=sys.stderr, flush=True)
                    try:
                        with engine.begin() as conn:
                            conn.execute(text(f"ALTER TABLE product ADD COLUMN {col_name} {col_sql}"))
                        print(f"Added {col_name} column to product table", file=sys.stderr, flush=True)
                    except Exception as e:
                        error_str = str(e).lower()
                        if "already exists" not in error_str and "duplicate" not in error_str:
                            print(f"Error adding {col_name} column: {e}", file=sys.stderr, flush=True)

            product_columns = [col["name"] for col in inspector.get_columns("product")]
            if "allow_in_configurator" not in product_columns:
                print("Adding allow_in_configurator column to product table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE product ADD COLUMN allow_in_configurator BOOLEAN DEFAULT FALSE"))
                    print("Added allow_in_configurator column to product table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding allow_in_configurator column: {e}", file=sys.stderr, flush=True)

            product_columns = [col["name"] for col in inspector.get_columns("product")]
            if "configurator_is_corner_box" not in product_columns:
                print("Adding configurator_is_corner_box column to product table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE product ADD COLUMN configurator_is_corner_box BOOLEAN NOT NULL DEFAULT FALSE"
                            )
                        )
                        conn.execute(
                            text(
                                "UPDATE product SET configurator_is_corner_box = TRUE "
                                "WHERE configurator_connection_profile IS NOT NULL"
                            )
                        )
                    print("Added configurator_is_corner_box column to product table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding configurator_is_corner_box column: {e}", file=sys.stderr, flush=True)

            product_columns = [col["name"] for col in inspector.get_columns("product")]
            if "configurator_is_starter_box" not in product_columns:
                print("Adding configurator_is_starter_box column to product table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE product ADD COLUMN configurator_is_starter_box BOOLEAN NOT NULL DEFAULT FALSE"
                            )
                        )
                    print("Added configurator_is_starter_box column to product table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding configurator_is_starter_box column: {e}", file=sys.stderr, flush=True)

            product_columns = [col["name"] for col in inspector.get_columns("product")]
            if "configurator_per_box" not in product_columns:
                print("Adding configurator_per_box column to product table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE product ADD COLUMN configurator_per_box BOOLEAN NOT NULL DEFAULT FALSE"
                            )
                        )
                        conn.execute(
                            text(
                                "UPDATE product SET configurator_per_box = TRUE "
                                "WHERE is_extra = TRUE AND allow_in_configurator = TRUE AND unit = 'Per Box'"
                            )
                        )
                    print("Added configurator_per_box column to product table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding configurator_per_box column: {e}", file=sys.stderr, flush=True)

            if has_quote_table and not inspector.has_table("quoteconfiguration"):
                print("Creating quoteconfiguration table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                """
                                CREATE TABLE IF NOT EXISTS quoteconfiguration (
                                    id SERIAL PRIMARY KEY,
                                    quote_id INTEGER NOT NULL UNIQUE REFERENCES quote(id),
                                    version INTEGER NOT NULL DEFAULT 1,
                                    configuration_json JSON NOT NULL DEFAULT '{}'::json,
                                    created_by_id INTEGER NOT NULL REFERENCES "user"(id),
                                    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                                    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                                )
                                """
                            )
                        )
                        conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_quoteconfiguration_quote_id ON quoteconfiguration (quote_id)"))
                    print("Created quoteconfiguration table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error creating quoteconfiguration table: {e}", file=sys.stderr, flush=True)

        # Step 11: Add is_giveaway to DiscountTemplate table
        has_discount_template_table = inspector.has_table("discounttemplate")
        if has_discount_template_table:
            dt_columns = [col['name'] for col in inspector.get_columns("discounttemplate")]
            if "is_giveaway" not in dt_columns:
                print("Adding is_giveaway column to discounttemplate table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE discounttemplate ADD COLUMN is_giveaway BOOLEAN DEFAULT FALSE"))
                    print("Added is_giveaway column to discounttemplate table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding is_giveaway column: {e}", file=sys.stderr, flush=True)

            # Step 11b: max_uses, expires_at on discounttemplate; discounttemplateredemption table
            dt_columns = [col["name"] for col in inspector.get_columns("discounttemplate")]
            if "max_uses" not in dt_columns:
                print("Adding max_uses column to discounttemplate table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE discounttemplate ADD COLUMN max_uses INTEGER"))
                    print("Added max_uses column to discounttemplate table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding max_uses column: {e}", file=sys.stderr, flush=True)
            dt_columns = [col["name"] for col in inspector.get_columns("discounttemplate")]
            if "expires_at" not in dt_columns:
                print("Adding expires_at column to discounttemplate table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE discounttemplate ADD COLUMN expires_at TIMESTAMP"))
                    print("Added expires_at column to discounttemplate table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding expires_at column: {e}", file=sys.stderr, flush=True)

        if not inspector.has_table("discounttemplateredemption"):
            print("Creating discounttemplateredemption table...", file=sys.stderr, flush=True)
            try:
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            """
                            CREATE TABLE discounttemplateredemption (
                                id SERIAL PRIMARY KEY,
                                template_id INTEGER NOT NULL REFERENCES discounttemplate(id) ON DELETE CASCADE,
                                quote_id INTEGER NOT NULL REFERENCES quote(id) ON DELETE CASCADE,
                                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                                CONSTRAINT uq_discount_redemption_template_quote UNIQUE (template_id, quote_id)
                            )
                            """
                        )
                    )
                print("Created discounttemplateredemption table", file=sys.stderr, flush=True)
            except Exception as e:
                error_str = str(e).lower()
                if "already exists" not in error_str and "duplicate" not in error_str:
                    print(f"Error creating discounttemplateredemption: {e}", file=sys.stderr, flush=True)
        
        # Step 12: Add parent_quote_item_id to QuoteItem table
        has_quoteitem_table = inspector.has_table("quoteitem")
        if has_quoteitem_table:
            quoteitem_columns = [col['name'] for col in inspector.get_columns("quoteitem")]
            if "parent_quote_item_id" not in quoteitem_columns:
                print("Adding parent_quote_item_id column to quoteitem table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE quoteitem ADD COLUMN parent_quote_item_id INTEGER REFERENCES quoteitem(id)"))
                    print("Added parent_quote_item_id column to quoteitem table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding parent_quote_item_id column: {e}", file=sys.stderr, flush=True)
        
        # Step 12b: Add line_type to QuoteItem table (DELIVERY/INSTALLATION excluded from product discount)
        if has_quoteitem_table:
            quoteitem_columns = [col['name'] for col in inspector.get_columns("quoteitem")]
            if "line_type" not in quoteitem_columns:
                print("Adding line_type column to quoteitem table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE quoteitem ADD COLUMN line_type VARCHAR(20)"))
                    print("Added line_type column to quoteitem table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding line_type column: {e}", file=sys.stderr, flush=True)

        # Step 12c: include_in_building_discount on QuoteItem (opt out of PRODUCT-scope discount per line)
        if has_quoteitem_table:
            quoteitem_columns = [col["name"] for col in inspector.get_columns("quoteitem")]
            if "include_in_building_discount" not in quoteitem_columns:
                print("Adding include_in_building_discount column to quoteitem table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE quoteitem ADD COLUMN include_in_building_discount BOOLEAN DEFAULT TRUE"
                            )
                        )
                    print("Added include_in_building_discount column to quoteitem table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding include_in_building_discount column: {e}", file=sys.stderr, flush=True)

        # Step 12d: installation_hours on QuoteItem (per-unit install time for custom lines)
        if has_quoteitem_table:
            quoteitem_columns = [col["name"] for col in inspector.get_columns("quoteitem")]
            if "installation_hours" not in quoteitem_columns:
                print("Adding installation_hours column to quoteitem table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text("ALTER TABLE quoteitem ADD COLUMN installation_hours NUMERIC(10, 2)")
                        )
                    print("Added installation_hours column to quoteitem table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding installation_hours column: {e}", file=sys.stderr, flush=True)

        # Step 13: Add read_at to SmsMessage table (unread tracking for received SMS)
        has_smsmessage_table = inspector.has_table("smsmessage")
        if has_smsmessage_table:
            sms_columns = [col['name'] for col in inspector.get_columns("smsmessage")]
            if "read_at" not in sms_columns:
                print("Adding read_at column to smsmessage table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE smsmessage ADD COLUMN read_at TIMESTAMP"))
                    print("Added read_at column to smsmessage table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding read_at column: {e}", file=sys.stderr, flush=True)

        # Step 13b: Add read_at to Email table (unread tracking for received inbound mail)
        has_email_table = inspector.has_table("email")
        if has_email_table:
            email_columns = [col["name"] for col in inspector.get_columns("email")]
            if "read_at" not in email_columns:
                print("Adding read_at column to email table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE email ADD COLUMN read_at TIMESTAMP"))
                        # Historical RECEIVED rows: treat as already read so deploy does not flood the UI
                        conn.execute(
                            text(
                                "UPDATE email SET read_at = COALESCE(received_at, created_at) "
                                "WHERE direction = 'RECEIVED'"
                            )
                        )
                    print("Added read_at column to email table and backfilled RECEIVED rows", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding read_at to email: {e}", file=sys.stderr, flush=True)

        # Step 13c: Scheduled SMS schema hardening (FAILED status + failure_reason)
        has_scheduledsms_table = inspector.has_table("scheduledsms")
        if has_scheduledsms_table:
            # Ensure enum includes FAILED for one-shot failure finalization.
            try:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TYPE scheduledsmsstatus ADD VALUE IF NOT EXISTS 'FAILED'"))
                print("Ensured scheduledsmsstatus enum value: FAILED", file=sys.stderr, flush=True)
            except Exception as e:
                error_str = str(e).lower()
                # Non-Postgres DBs or preexisting enum values can safely continue.
                if "already exists" not in error_str and "duplicate" not in error_str:
                    print(f"Warning: could not ensure scheduledsmsstatus value FAILED: {e}", file=sys.stderr, flush=True)

            scheduledsms_columns = [col["name"] for col in inspector.get_columns("scheduledsms")]
            if "failure_reason" not in scheduledsms_columns:
                print("Adding failure_reason column to scheduledsms table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE scheduledsms ADD COLUMN failure_reason TEXT"))
                    print("Added failure_reason column to scheduledsms table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding failure_reason to scheduledsms: {e}", file=sys.stderr, flush=True)

        # Step 13d: Scheduled email table (created by SQLModel.create_all; enum hardening on Postgres)
        has_scheduledemail_table = inspector.has_table("scheduledemail")
        if has_scheduledemail_table:
            try:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TYPE scheduledemailstatus ADD VALUE IF NOT EXISTS 'FAILED'"))
                print("Ensured scheduledemailstatus enum value: FAILED", file=sys.stderr, flush=True)
            except Exception as e:
                error_str = str(e).lower()
                if "already exists" not in error_str and "duplicate" not in error_str:
                    print(f"Warning: could not ensure scheduledemailstatus value FAILED: {e}", file=sys.stderr, flush=True)

            scheduledemail_columns = [col["name"] for col in inspector.get_columns("scheduledemail")]
            if "failure_reason" not in scheduledemail_columns:
                print("Adding failure_reason column to scheduledemail table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE scheduledemail ADD COLUMN failure_reason TEXT"))
                    print("Added failure_reason column to scheduledemail table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding failure_reason to scheduledemail: {e}", file=sys.stderr, flush=True)

        # Step 14: ReminderRule customer outreach + CustomerOutreachSend audit table
        if has_reminder_rule_table:
            outreach_alters = [
                ("customer_outreach_channel", "ALTER TABLE reminderrule ADD COLUMN customer_outreach_channel VARCHAR(10)"),
                ("customer_outreach_sms_template_id", "ALTER TABLE reminderrule ADD COLUMN customer_outreach_sms_template_id INTEGER REFERENCES smstemplate(id)"),
                ("customer_outreach_email_template_id", "ALTER TABLE reminderrule ADD COLUMN customer_outreach_email_template_id INTEGER REFERENCES emailtemplate(id)"),
                ("customer_outreach_cooldown_days", "ALTER TABLE reminderrule ADD COLUMN customer_outreach_cooldown_days INTEGER DEFAULT 14 NOT NULL"),
                ("outreach_enabled_from_utc", "ALTER TABLE reminderrule ADD COLUMN outreach_enabled_from_utc TIMESTAMP"),
                (
                    "customer_outreach_on_lead_create",
                    "ALTER TABLE reminderrule ADD COLUMN customer_outreach_on_lead_create BOOLEAN DEFAULT FALSE NOT NULL",
                ),
            ]
            for col_name, ddl in outreach_alters:
                rr_columns = [col["name"] for col in inspector.get_columns("reminderrule")]
                if col_name not in rr_columns:
                    print(f"Adding {col_name} to reminderrule...", file=sys.stderr, flush=True)
                    try:
                        with engine.begin() as conn:
                            conn.execute(text(ddl))
                    except Exception as e:
                        error_str = str(e).lower()
                        if "already exists" not in error_str and "duplicate" not in error_str:
                            print(f"Error adding {col_name} to reminderrule: {e}", file=sys.stderr, flush=True)

            try:
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            "UPDATE reminderrule SET customer_outreach_cooldown_days = 14 "
                            "WHERE customer_outreach_cooldown_days IS NULL"
                        )
                    )
            except Exception:
                pass

        has_outreach_table = inspector.has_table("customeroutreachsend")
        if not has_outreach_table:
            print("Creating customeroutreachsend table...", file=sys.stderr, flush=True)
            try:
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            """
                            CREATE TABLE customeroutreachsend (
                                id SERIAL PRIMARY KEY,
                                reminder_rule_id INTEGER NOT NULL REFERENCES reminderrule(id) ON DELETE CASCADE,
                                customer_id INTEGER NOT NULL REFERENCES customer(id) ON DELETE CASCADE,
                                channel VARCHAR(10) NOT NULL,
                                lead_id INTEGER REFERENCES lead(id) ON DELETE SET NULL,
                                quote_id INTEGER REFERENCES quote(id) ON DELETE SET NULL,
                                external_message_id VARCHAR(512),
                                status VARCHAR(16) NOT NULL DEFAULT 'SENT',
                                failure_reason TEXT,
                                sent_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                            )
                            """
                        )
                    )
                    conn.execute(
                        text(
                            "CREATE INDEX ix_customeroutreachsend_rule_lead ON customeroutreachsend (reminder_rule_id, lead_id)"
                        )
                    )
                    conn.execute(
                        text(
                            "CREATE INDEX ix_customeroutreachsend_rule_quote ON customeroutreachsend (reminder_rule_id, quote_id)"
                        )
                    )
                print("Created customeroutreachsend table", file=sys.stderr, flush=True)
            except Exception as e:
                error_str = str(e).lower()
                if "already exists" not in error_str and "duplicate" not in error_str:
                    print(f"Error creating customeroutreachsend: {e}", file=sys.stderr, flush=True)
        else:
            outreach_columns = [col["name"] for col in inspector.get_columns("customeroutreachsend")]
            if "status" not in outreach_columns:
                print("Adding status column to customeroutreachsend table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE customeroutreachsend "
                                "ADD COLUMN status VARCHAR(16) DEFAULT 'SENT' NOT NULL"
                            )
                        )
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding status to customeroutreachsend: {e}", file=sys.stderr, flush=True)
            if "failure_reason" not in outreach_columns:
                print("Adding failure_reason column to customeroutreachsend table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE customeroutreachsend ADD COLUMN failure_reason TEXT"))
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding failure_reason to customeroutreachsend: {e}", file=sys.stderr, flush=True)

        # Post-install review request: order timestamps and reminder.order_id
        if inspector.has_table("customer_order"):
            order_columns = [col["name"] for col in inspector.get_columns("customer_order")]
            for col_name, col_type in (
                ("installation_completed_at", "TIMESTAMP"),
                ("installation_scheduled_at", "TIMESTAMP"),
                ("installation_scheduled_end_at", "TIMESTAMP"),
                ("review_request_customer_sent_at", "TIMESTAMP"),
                ("review_request_customer_channel", "VARCHAR(16)"),
            ):
                if col_name not in order_columns:
                    try:
                        with engine.begin() as conn:
                            conn.execute(text(f"ALTER TABLE customer_order ADD COLUMN {col_name} {col_type}"))
                        print(f"Added {col_name} to customer_order", file=sys.stderr, flush=True)
                    except Exception as e:
                        error_str = str(e).lower()
                        if "already exists" not in error_str and "duplicate" not in error_str:
                            print(f"Warning adding {col_name} to customer_order: {e}", file=sys.stderr, flush=True)
            try:
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            "CREATE INDEX IF NOT EXISTS ix_customer_order_installation_completed_at "
                            "ON customer_order (installation_completed_at)"
                        )
                    )
            except Exception as e:
                err = str(e).lower()
                if "already exists" not in err and "duplicate" not in err:
                    print(f"Warning: ix_customer_order_installation_completed_at: {e}", file=sys.stderr, flush=True)

        if has_reminder_table or inspector.has_table("reminder"):
            for enum_type, enum_value in (
                ("remindertype", "REQUEST_REVIEW"),
                ("suggestedaction", "REQUEST_REVIEW"),
            ):
                try:
                    with engine.begin() as conn:
                        conn.execute(text(f"ALTER TYPE {enum_type} ADD VALUE IF NOT EXISTS '{enum_value}'"))
                    print(f"Added {enum_type} enum value: {enum_value}", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str:
                        print(f"Warning: could not add {enum_type} value {enum_value}: {e}", file=sys.stderr, flush=True)
            reminder_columns = [col["name"] for col in inspector.get_columns("reminder")]
            if "order_id" not in reminder_columns:
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE reminder ADD COLUMN order_id INTEGER "
                                "REFERENCES customer_order(id)"
                            )
                        )
                    print("Added order_id to reminder", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Warning adding order_id to reminder: {e}", file=sys.stderr, flush=True)
            reminder_columns = [col["name"] for col in inspector.get_columns("reminder")]
            for col_name, col_type in (
                ("stale_reference_at", "TIMESTAMP"),
                ("stale_source_label", "VARCHAR(64)"),
            ):
                if col_name not in reminder_columns:
                    try:
                        with engine.begin() as conn:
                            conn.execute(text(f"ALTER TABLE reminder ADD COLUMN {col_name} {col_type}"))
                        print(f"Added {col_name} to reminder", file=sys.stderr, flush=True)
                    except Exception as e:
                        error_str = str(e).lower()
                        if "already exists" not in error_str and "duplicate" not in error_str:
                            print(f"Warning adding {col_name} to reminder: {e}", file=sys.stderr, flush=True)

        if inspector.has_table("weeklyplanitem"):
            wp_columns = [col["name"] for col in inspector.get_columns("weeklyplanitem")]
            for col_name, col_type in (
                ("days_stale", "INTEGER"),
                ("stale_reference_at", "TIMESTAMP"),
                ("stale_source_label", "VARCHAR(64)"),
            ):
                if col_name not in wp_columns:
                    try:
                        with engine.begin() as conn:
                            conn.execute(text(f"ALTER TABLE weeklyplanitem ADD COLUMN {col_name} {col_type}"))
                        print(f"Added {col_name} to weeklyplanitem", file=sys.stderr, flush=True)
                    except Exception as e:
                        error_str = str(e).lower()
                        if "already exists" not in error_str and "duplicate" not in error_str:
                            print(f"Warning adding {col_name} to weeklyplanitem: {e}", file=sys.stderr, flush=True)

        # Standard specification sheet (company default + per-quote override + per-send flag)
        has_company_settings = inspector.has_table("companysettings")
        if has_company_settings:
            company_columns = [col["name"] for col in inspector.get_columns("companysettings")]
            if "default_specification_sheet" not in company_columns:
                print("Adding default_specification_sheet column to companysettings table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE companysettings ADD COLUMN default_specification_sheet TEXT"))
                    print("Added default_specification_sheet column to companysettings table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding default_specification_sheet column: {e}", file=sys.stderr, flush=True)

            if "default_specification_sheet_url" not in company_columns:
                print("Adding default_specification_sheet_url column to companysettings table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE companysettings ADD COLUMN default_specification_sheet_url TEXT"))
                    print("Added default_specification_sheet_url column to companysettings table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding default_specification_sheet_url column: {e}", file=sys.stderr, flush=True)

        if has_quote_table:
            quote_columns = [col["name"] for col in inspector.get_columns("quote")]
            if "specification_sheet" not in quote_columns:
                print("Adding specification_sheet column to quote table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE quote ADD COLUMN specification_sheet TEXT"))
                    print("Added specification_sheet column to quote table", file=sys.stderr, flush=True)
                except Exception as col_error:
                    error_str = str(col_error).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Warning: Could not add specification_sheet column: {col_error}", file=sys.stderr, flush=True)
            quote_columns = [col["name"] for col in inspector.get_columns("quote")]
            if "include_specification_sheet" not in quote_columns:
                print("Adding include_specification_sheet column to quote table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE quote ADD COLUMN include_specification_sheet BOOLEAN DEFAULT FALSE"))
                    print("Added include_specification_sheet column to quote table", file=sys.stderr, flush=True)
                except Exception as col_error:
                    error_str = str(col_error).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Warning: Could not add include_specification_sheet column: {col_error}", file=sys.stderr, flush=True)
            quote_columns = [col["name"] for col in inspector.get_columns("quote")]
            if "payment_link_url" not in quote_columns:
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text("ALTER TABLE quote ADD COLUMN payment_link_url VARCHAR(2048)")
                        )
                    print("Added payment_link_url to quote", file=sys.stderr, flush=True)
                except Exception as e:
                    if "already exists" not in str(e).lower():
                        print(f"Warning adding payment_link_url to quote: {e}", file=sys.stderr, flush=True)

        if inspector.has_table("customer_order"):
            order_columns = [col["name"] for col in inspector.get_columns("customer_order")]
            if "specification_sheet" not in order_columns:
                print("Adding specification_sheet column to customer_order table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE customer_order ADD COLUMN specification_sheet TEXT"))
                    print("Added specification_sheet column to customer_order table", file=sys.stderr, flush=True)
                except Exception as col_error:
                    error_str = str(col_error).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Warning: Could not add specification_sheet to customer_order: {col_error}", file=sys.stderr, flush=True)

        if inspector.has_table("quoteemail"):
            quoteemail_columns = [col["name"] for col in inspector.get_columns("quoteemail")]
            if "include_specification_sheet" not in quoteemail_columns:
                print("Adding include_specification_sheet column to quoteemail table...", file=sys.stderr, flush=True)
                try:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE quoteemail ADD COLUMN include_specification_sheet BOOLEAN DEFAULT FALSE"))
                    print("Added include_specification_sheet column to quoteemail table", file=sys.stderr, flush=True)
                except Exception as e:
                    error_str = str(e).lower()
                    if "already exists" not in error_str and "duplicate" not in error_str:
                        print(f"Error adding include_specification_sheet to quoteemail: {e}", file=sys.stderr, flush=True)

        # Facebook advert schema: handled by _ensure_facebook_advert_schema() immediately after create_all.

        # messenger_message table is created by SQLModel.metadata.create_all() when MessengerMessage model is imported

        _ensure_list_performance_indexes(engine)

        print("Migration check completed", file=sys.stderr, flush=True)
    except Exception as e:
        # Log error but don't crash - migration might have already run
        import traceback
        print(f"Migration error: {e}", file=sys.stderr, flush=True)
        print(traceback.format_exc(), file=sys.stderr, flush=True)

    try:
        with Session(engine) as session:
            from app.system_user_service import get_or_create_system_user

            get_or_create_system_user(session)
    except Exception as e:
        print(f"System user ensure skipped: {e}", file=sys.stderr, flush=True)

    try:
        with Session(engine) as session:
            from app.test_customer_service import ensure_test_customer

            ensure_test_customer(session)
    except Exception as e:
        print(f"Test customer ensure skipped: {e}", file=sys.stderr, flush=True)

    try:
        with Session(engine) as session:
            from app.bank_details_crypto import encrypt_existing_plaintext_values

            encrypt_existing_plaintext_values(session)
    except Exception as e:
        print(f"Bank details encryption migration skipped: {e}", file=sys.stderr, flush=True)

    try:
        with Session(engine) as session:
            from app.mailbox_crypto import encrypt_existing_plaintext_mailbox_passwords

            encrypt_existing_plaintext_mailbox_passwords(session)
    except Exception as e:
        print(f"Mailbox password encryption migration skipped: {e}", file=sys.stderr, flush=True)

    try:
        with Session(engine) as session:
            from app.archive_service import apply_auto_archive

            r = apply_auto_archive(session)
            if r["leads_archived"] or r["quotes_archived"]:
                print(f"Auto-archive on startup: {r}", file=sys.stderr, flush=True)
    except Exception as e:
        print(f"Auto-archive pass skipped: {e}", file=sys.stderr, flush=True)


def get_session() -> Generator[Session, None, None]:
    with Session(engine) as session:
        yield session
