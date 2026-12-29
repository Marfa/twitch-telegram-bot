-- FACEIT leftovers after the feature was removed from the bot.
-- @expand
-- Dual-run still serves the previous color, which SELECTs these columns.
SELECT 1;
-- @contract
DELETE FROM subscriptions WHERE twitch_user_id LIKE 'faceit:%';
DROP TABLE IF EXISTS faceit_prefs;
ALTER TABLE subscriptions DROP COLUMN IF EXISTS faceit_player_id;
ALTER TABLE subscriptions DROP COLUMN IF EXISTS faceit_game;
ALTER TABLE subscriptions DROP COLUMN IF EXISTS faceit_nickname;
ALTER TABLE subscriptions DROP COLUMN IF EXISTS notify_faceit_match_ready;
ALTER TABLE subscriptions DROP COLUMN IF EXISTS notify_faceit_match_finished;
ALTER TABLE subscriptions DROP COLUMN IF EXISTS faceit_match_seen;
