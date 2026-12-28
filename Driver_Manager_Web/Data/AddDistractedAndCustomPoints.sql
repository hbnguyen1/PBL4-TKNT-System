ALTER TABLE ai_driving_events
    MODIFY COLUMN points_deducted TINYINT UNSIGNED NOT NULL DEFAULT 0;

UPDATE ai_driving_events
SET points_deducted = CASE event_type
    WHEN 'phone_use' THEN 3
    WHEN 'drowsy' THEN 1
    ELSE 0
END
WHERE event_type IN ('phone_use', 'drowsy') AND points_deducted = 0;
