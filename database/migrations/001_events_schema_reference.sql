-- Qatari Virtual Events System — Schema & Index Reference for Bumy
-- Do NOT run automatically from application code.
-- Review against production INFORMATION_SCHEMA before applying any changes.

-- 1. Ensure events_weekly_claim_sync matches related Events tables:
-- ALTER TABLE events_weekly_claim_sync
--     MODIFY COLUMN week_id VARCHAR(10) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL,
--     MODIFY COLUMN event_id CHAR(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL;

-- 2. Required concurrency-safety unique constraints on events_weekly_claims:
--    a) Prevent two simultaneous active claims for the same event in a week
--       (active_claim is 1 for claimed rows and NULL for cancelled rows, so
--        multiple historical cancelled rows remain allowed):
--       UNIQUE KEY uq_events_active_claim (week_id, event_id, active_claim)
--
--    b) Prevent a Coordinator from exceeding 2 active claims simultaneously
--       (coordinator_claim_slot is 1 or 2 for active Coordinator claims and
--        NULL when cancelled/released or for non-Coordinator claims):
--       UNIQUE KEY uq_events_coordinator_slot (week_id, claimed_by, coordinator_claim_slot)

-- 3. Required unique constraint on events_weekly_claim_sync:
--    PRIMARY KEY (week_id, event_id)

-- 4. Required unique constraint on events_coordinator_activity_checks:
--    UNIQUE KEY uq_activity_check_week (coordinator_id, week_id, is_test)
