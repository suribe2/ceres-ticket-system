-- upgrade.sql
-- Brings a database created from an older schema.sql up to date.
-- Safe to run more than once. New databases only need schema.sql.

-- DS-05: Rate Limit Table (SEC-03, SEC-06)
CREATE TABLE IF NOT EXISTS ds_05_rate_limits (
    event_id BIGSERIAL PRIMARY KEY,
    event_type VARCHAR(20) NOT NULL
        CHECK (event_type IN ('ticket', 'failed_login')),
    email VARCHAR(255) NOT NULL,
    ip_address VARCHAR(45) NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_ds_05_email ON ds_05_rate_limits(event_type, email, created_at);
CREATE INDEX IF NOT EXISTS idx_ds_05_ip ON ds_05_rate_limits(event_type, ip_address, created_at);

-- DS-03: add a status lookup row for every ticket saved before DS-03 was used
INSERT INTO ds_03 (ticket_id, employee_email, status)
SELECT ticket_id, employee_email, status
FROM ds_01
ON CONFLICT (ticket_id) DO UPDATE SET status = EXCLUDED.status;
