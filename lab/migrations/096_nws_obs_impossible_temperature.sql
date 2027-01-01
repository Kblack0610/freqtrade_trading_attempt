-- nws_obs readings that carry an impossible temperature (KDCA 2026-12-09 stored a low of -78 F from 18:13 UTC, tr-742).
-- lab/inputs/nws.py now drops such a value on read; this removes what it stored before. A reading is the day so far, so
-- the later ones of a day with a bad low are all bad; the readers of an as_of take the newest earlier reading.
DELETE FROM input_readings
WHERE input = 'nws_obs'
  AND ((value->>'low')::numeric NOT BETWEEN -70 AND 135 OR (value->>'high')::numeric NOT BETWEEN -70 AND 135);
