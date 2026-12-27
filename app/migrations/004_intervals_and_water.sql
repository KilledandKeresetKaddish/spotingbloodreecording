-- 004: medications taken every few days, and water reminders that count from the last cup.
-- The rules are in SPEC.md, section 「小修桌面」.

ALTER TABLE items ADD COLUMN remind_every INTEGER NOT NULL DEFAULT 1;  -- 每几天吃一次，1 是每天
ALTER TABLE items ADD COLUMN remind_from  TEXT;                        -- 每几天一次的药：设的时候说的「下次」，YYYY-MM-DD
ALTER TABLE items ADD COLUMN remind_after INTEGER NOT NULL DEFAULT 0;  -- 那时候最新的一条记录；比它新的才会把「下次」往后推

-- 喝水不再有固定的钟点，设置放在 settings 的 water_* 里
DELETE FROM item_reminders WHERE item_id IN (SELECT id FROM items WHERE role = 'water');

-- 哪一次提醒算处理过，以后每次从记录里现算。这张表从这一版起只记在弹窗上按过的：
-- 药的 date、time 是弹窗上的当地日期和钟点；喝水的是 UTC。at 是按下的时刻
DELETE FROM reminder_done;
