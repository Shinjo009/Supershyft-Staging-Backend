-- Remove family gift notification bindings and deactivate legacy gift services.
BEGIN;
DELETE FROM notification_events
WHERE event_code IN ('family.gift_sent', 'family.gift_received');
DELETE FROM engagement_notifications
WHERE event_code IN ('family.gift_sent', 'family.gift_received');
UPDATE notification_services
SET is_active = false
WHERE service_key IN (
  'family-onboard-sender-whatsapp',
  'family-onboard-sender-email',
  'family-onboard-receiver-whatsapp',
  'family-onboard-receiver-email'
);
COMMIT;