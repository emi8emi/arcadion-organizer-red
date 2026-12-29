-- When each cleanup pass was pulled (epoch ms; NULL = unknown): the same pull uploaded in two logs is one pass.
ALTER TABLE cleanup_passes ADD COLUMN pulled_ms BIGINT;
-- Passes stored before this: the start is known for the pulls whose scores are kept.
UPDATE cleanup_passes p SET pulled_ms = t.at_ms
FROM (SELECT c.lodestone_id, split_part(e.key, '#', 1) AS code, split_part(e.key, '#', 2) AS fight_no,
             MAX((e.value ->> 'at')::numeric)::bigint AS at_ms
      FROM prog_scores s JOIN characters c ON c.id = s.character_id
      CROSS JOIN LATERAL jsonb_each(s.state::jsonb -> 'pulls') AS e
      WHERE (e.value ->> 'at')::numeric > 0
      GROUP BY 1, 2, 3) t
WHERE t.lodestone_id = p.lodestone_id AND t.code = p.report_code AND t.fight_no = p.fight_no::text;
