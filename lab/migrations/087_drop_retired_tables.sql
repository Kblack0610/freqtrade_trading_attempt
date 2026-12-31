-- tr-673: drop the tables whose writers tr-606 (#383) deleted. Nothing in lab/, web/ or ci/ reads them since, and
-- home-config has no query on them. The trader-postgres-backup dump of 2026-12-30 holds their last rows; restore one
-- from that dump if it is ever wanted.
DROP VIEW tiers;
DROP TABLE tier_moves;
DROP TABLE suggestions;
DROP TABLE climate_scorecard;
DROP TABLE horizon_verdict;
DROP TABLE research_events;
DROP TABLE research_state;
DROP TABLE overlay_daily;
DROP TABLE overlay_windows;
DROP TABLE overlays;
DROP TABLE markouts;
DROP TABLE calibration;
DROP TABLE calibration_outcomes;
DROP TABLE shadow_marks;
DROP TABLE shadow_accounts;
