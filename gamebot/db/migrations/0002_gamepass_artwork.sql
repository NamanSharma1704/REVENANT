-- Cover art for Game Pass games (small thumbnails in /gamepass lists).
-- image_checked = 1 once a lookup completed, even if no picture was found.

ALTER TABLE gamepass_entries ADD COLUMN image_url TEXT;
ALTER TABLE gamepass_entries ADD COLUMN image_checked INTEGER NOT NULL DEFAULT 0;
CREATE INDEX idx_gp_entries_norm_title ON gamepass_entries (norm_title);
