-- Apply with a database account that has CREATE TABLE privileges.
CREATE TABLE IF NOT EXISTS events_weekly_publications (
    week_id VARCHAR(10) NOT NULL PRIMARY KEY,
    week_start DATE NOT NULL,
    week_end DATE NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    channel_id VARCHAR(32) NOT NULL,
    message_id VARCHAR(32) NULL,
    thread_id VARCHAR(32) NULL,
    thread_status VARCHAR(16) NOT NULL DEFAULT 'pending',
    published_at DATETIME NULL,
    coordinator_pinged TINYINT(1) NOT NULL DEFAULT 0,
    leader_pinged TINYINT(1) NOT NULL DEFAULT 0,
    google_sync_at DATETIME NULL,
    event_count INT UNSIGNED NOT NULL DEFAULT 0,
    last_error TEXT NULL,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        ON UPDATE CURRENT_TIMESTAMP,
    INDEX idx_events_publication_status (status, week_start)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS events_weekly_events (
    week_id VARCHAR(10) NOT NULL,
    event_id CHAR(64) NOT NULL,
    row_reference VARCHAR(128) NOT NULL,
    event_name TEXT NOT NULL,
    event_date DATE NOT NULL,
    route TEXT NULL,
    aircraft TEXT NULL,
    event_time VARCHAR(255) NULL,
    event_lead TEXT NULL,
    description TEXT NULL,
    is_active TINYINT(1) NOT NULL DEFAULT 1,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (week_id, event_id),
    INDEX idx_events_schedule_date (week_id, event_date, is_active)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS events_weekly_claims (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    week_id VARCHAR(10) NOT NULL,
    event_id CHAR(64) NOT NULL,
    event_name TEXT NOT NULL,
    event_date DATE NOT NULL,
    claimed_by VARCHAR(32) NOT NULL,
    selected_time VARCHAR(32) NULL,
    coordinator_claim_slot TINYINT UNSIGNED NULL,
    claimed_at DATETIME NOT NULL,
    thread_id VARCHAR(32) NOT NULL,
    claim_status VARCHAR(16) NOT NULL DEFAULT 'claimed',
    active_claim TINYINT(1) NULL DEFAULT 1,
    notification_status VARCHAR(16) NOT NULL DEFAULT 'pending',
    notification_attempts TINYINT UNSIGNED NOT NULL DEFAULT 0,
    notification_mention_message_id VARCHAR(32) NULL,
    notification_message_id VARCHAR(32) NULL,
    notification_time_request_message_id VARCHAR(32) NULL,
    notification_error TEXT NULL,
    cancellation_status VARCHAR(16) NOT NULL DEFAULT 'not_required',
    cancellation_message_id VARCHAR(32) NULL,
    cancellation_attempts TINYINT UNSIGNED NOT NULL DEFAULT 0,
    cancellation_error TEXT NULL,
    cancelled_by VARCHAR(32) NULL,
    cancelled_at DATETIME NULL,
    reminder_at DATETIME NULL,
    reminder_status VARCHAR(16) NOT NULL DEFAULT 'not_scheduled',
    reminder_attempts TINYINT UNSIGNED NOT NULL DEFAULT 0,
    reminder_message_id VARCHAR(32) NULL,
    reminder_error TEXT NULL,
    UNIQUE KEY uq_events_week_event_active_claim (week_id, event_id, active_claim),
    UNIQUE KEY uq_events_week_coordinator_claim_slot
        (week_id, claimed_by, coordinator_claim_slot),
    INDEX idx_events_pending_reminders (reminder_status, reminder_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS events_force_send_audit (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    week_id VARCHAR(10) NOT NULL,
    initiated_by VARCHAR(32) NOT NULL,
    action VARCHAR(24) NOT NULL,
    initiated_at DATETIME NOT NULL,
    INDEX idx_events_force_audit_week (week_id, initiated_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS events_coordinator_activity_checks (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    coordinator_id VARCHAR(32) NOT NULL,
    week_id VARCHAR(10) NOT NULL,
    is_test TINYINT(1) NOT NULL DEFAULT 0,
    dm_delivery_status VARCHAR(24) NOT NULL,
    dm_message_id VARCHAR(32) NULL,
    dm_sent_at DATETIME NULL,
    staff_message_status VARCHAR(24) NOT NULL DEFAULT 'not_required',
    staff_message_id VARCHAR(32) NULL,
    response_text TEXT NULL,
    response_received_at DATETIME NULL,
    response_notification_status VARCHAR(24) NOT NULL DEFAULT 'not_required',
    response_notification_message_id VARCHAR(32) NULL,
    timeout_notification_status VARCHAR(24) NOT NULL DEFAULT 'not_required',
    timeout_notification_message_id VARCHAR(32) NULL,
    timeout_notification_sent_at DATETIME NULL,
    had_opportunity TINYINT(1) NOT NULL DEFAULT 0,
    active_claim_count TINYINT UNSIGNED NOT NULL DEFAULT 0,
    test_reset_token VARCHAR(128) NULL,
    last_error TEXT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_events_coordinator_activity_week
        (coordinator_id, week_id, is_test),
    INDEX idx_events_activity_deadline
        (dm_delivery_status, timeout_notification_status, dm_sent_at),
    INDEX idx_events_activity_dm_reply
        (coordinator_id, dm_message_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
