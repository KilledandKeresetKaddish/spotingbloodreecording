-- 005: presses that arrive late, and the last 跳过
-- IF NOT EXISTS：0.4.0 以前的升级中途断过的库，表已经在了

-- 改提醒设置之前是什么样，留 30 天。按键可能几天后才送到，照弹窗同步那时的设置算
CREATE TABLE IF NOT EXISTS replaced_reminders (
    item_id      TEXT NOT NULL,
    times        TEXT NOT NULL,     -- {"13:00": 加上它的时刻, …}
    remind_every INTEGER NOT NULL,  -- 这三样和 items 里的同名
    remind_from  TEXT,
    remind_after INTEGER NOT NULL,
    until        TEXT NOT NULL      -- 换掉的时刻，UTC
);

-- 最近一次「跳过」，不用每次同步都读全部
CREATE INDEX IF NOT EXISTS idx_reminder_done_skipped ON reminder_done(item_id, at) WHERE status = 'skipped';

-- desk_keys 从这一版起多一种键：'popup:' + 第一张弹窗的 id，值是这一次已经答到第几张弹窗
