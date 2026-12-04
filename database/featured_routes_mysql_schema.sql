-- Apply this schema to the MySQL database named `featured_routes`.
-- The bot uses the existing DB_HOST, DB_USER, and DB_PASSWORD credentials.
CREATE TABLE IF NOT EXISTS featured_route_publications (
    feature_date DATE NOT NULL PRIMARY KEY,
    airport_name VARCHAR(255) NOT NULL,
    airport_icao CHAR(4) NOT NULL,
    channel_id BIGINT UNSIGNED NOT NULL,
    message_id BIGINT UNSIGNED NULL,
    status ENUM('sending', 'published', 'failed') NOT NULL,
    route_snapshot JSON NOT NULL,
    last_error TEXT NULL,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    published_at DATETIME NULL
);
