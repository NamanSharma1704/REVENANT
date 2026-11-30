-- Initial schema. Applied by gamebot.db.Database.migrate().
-- Timestamps are ISO 8601 strings in UTC; dates are YYYY-MM-DD.

CREATE TABLE guild_settings (
    guild_id                INTEGER PRIMARY KEY,
    epic_channel_id         INTEGER,
    deals_channel_id        INTEGER,
    gp_added_channel_id     INTEGER,
    gp_leaving_channel_id   INTEGER,
    gp_upcoming_channel_id  INTEGER,
    leaving_reminders       INTEGER NOT NULL DEFAULT 1,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL
);

-- Epic giveaways discovered so far (one row per game per promotion window).
CREATE TABLE epic_giveaways (
    promo_key        TEXT PRIMARY KEY,
    offer_id         TEXT NOT NULL,
    title            TEXT NOT NULL,
    start_at         TEXT NOT NULL,
    end_at           TEXT NOT NULL,
    is_free_to_play  INTEGER NOT NULL DEFAULT 0,
    data             TEXT NOT NULL,
    first_seen       TEXT NOT NULL,
    last_seen        TEXT NOT NULL
);
CREATE INDEX idx_epic_end ON epic_giveaways (end_at);

-- Latest known price per game per shop.
CREATE TABLE deals (
    source                 TEXT NOT NULL,
    game_id                TEXT NOT NULL,
    shop_id                TEXT NOT NULL,
    title                  TEXT NOT NULL,
    price_minor            INTEGER NOT NULL,
    regular_minor          INTEGER NOT NULL,
    currency               TEXT NOT NULL,
    cut                    INTEGER NOT NULL,
    data                   TEXT NOT NULL,
    first_seen             TEXT NOT NULL,
    last_seen              TEXT NOT NULL,
    announced_price_minor  INTEGER,
    announced_at           TEXT,
    PRIMARY KEY (source, game_id, shop_id)
);
CREATE INDEX idx_deals_last_seen ON deals (last_seen);

-- Append-only log: one row whenever a price changes.
CREATE TABLE price_history (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    source         TEXT NOT NULL,
    game_id        TEXT NOT NULL,
    shop_id        TEXT NOT NULL,
    price_minor    INTEGER NOT NULL,
    regular_minor  INTEGER NOT NULL,
    currency       TEXT NOT NULL,
    cut            INTEGER NOT NULL,
    observed_at    TEXT NOT NULL
);
CREATE INDEX idx_price_history_game ON price_history (source, game_id, shop_id, observed_at);

CREATE TABLE gamepass_articles (
    guid               TEXT PRIMARY KEY,
    url                TEXT NOT NULL,
    title              TEXT NOT NULL,
    published_at       TEXT NOT NULL,
    categories         TEXT NOT NULL,
    summary            TEXT,
    image_url          TEXT,
    is_catalog_update  INTEGER NOT NULL DEFAULT 0,
    first_seen         TEXT NOT NULL
);
CREATE INDEX idx_gp_articles_published ON gamepass_articles (published_at);

CREATE TABLE gamepass_entries (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    category         TEXT NOT NULL CHECK (category IN ('added', 'upcoming', 'leaving')),
    title            TEXT NOT NULL,
    norm_title       TEXT NOT NULL,
    event_date       TEXT,
    date_text        TEXT,
    platforms        TEXT NOT NULL,
    tiers            TEXT NOT NULL,
    notes            TEXT NOT NULL,
    article_guid     TEXT REFERENCES gamepass_articles (guid),
    promoted_from    INTEGER REFERENCES gamepass_entries (id),
    promoted         INTEGER NOT NULL DEFAULT 0,
    reminder_7_sent  INTEGER NOT NULL DEFAULT 0,
    reminder_2_sent  INTEGER NOT NULL DEFAULT 0,
    first_seen       TEXT NOT NULL
);
CREATE INDEX idx_gp_entries_title ON gamepass_entries (category, norm_title);
CREATE INDEX idx_gp_entries_date ON gamepass_entries (category, event_date);

-- Outbox. UNIQUE (kind, dedup_key) is what stops anything being announced twice.
CREATE TABLE notifications (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    kind           TEXT NOT NULL,
    dedup_key      TEXT NOT NULL,
    group_key      TEXT,
    payload        TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    dispatched_at  TEXT,
    attempts       INTEGER NOT NULL DEFAULT 0,
    UNIQUE (kind, dedup_key)
);
CREATE INDEX idx_notifications_pending ON notifications (dispatched_at, created_at);

-- Which guild received which notification (history, and resume after a crash).
CREATE TABLE notification_deliveries (
    notification_id  INTEGER NOT NULL REFERENCES notifications (id) ON DELETE CASCADE,
    guild_id         INTEGER NOT NULL,
    channel_id       INTEGER NOT NULL,
    message_id       INTEGER,
    status           TEXT NOT NULL CHECK (status IN ('sent', 'failed')),
    error            TEXT,
    sent_at          TEXT NOT NULL,
    PRIMARY KEY (notification_id, guild_id)
);

CREATE TABLE sync_status (
    source                TEXT PRIMARY KEY,
    last_attempt_at       TEXT,
    last_success_at       TEXT,
    last_error            TEXT,
    last_duration_ms      INTEGER,
    last_result           TEXT,
    consecutive_failures  INTEGER NOT NULL DEFAULT 0
);

-- Lease so two bot processes sharing one database never run the same job.
CREATE TABLE job_locks (
    name        TEXT PRIMARY KEY,
    owner       TEXT NOT NULL,
    expires_at  TEXT NOT NULL
);
