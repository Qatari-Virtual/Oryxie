-- Apply manually before deploying the Saturday blank-schedule reminder.
CREATE TABLE IF NOT EXISTS events_blank_schedule_reminders (
    week_id VARCHAR(10) NOT NULL PRIMARY KEY,
    week_start DATE NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    lease_token CHAR(32) NULL,
    lease_until DATETIME NULL,
    message_id VARCHAR(32) NULL,
    last_error TEXT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        ON UPDATE CURRENT_TIMESTAMP,
    INDEX idx_events_blank_reminder_recovery (status, lease_until)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
