-- 003: reminders for 小修桌面. The rules are in SPEC.md, section 「小修桌面」.

-- 每个提醒项目每天的钟点
CREATE TABLE item_reminders (
    item_id TEXT NOT NULL REFERENCES items(id),
    time    TEXT NOT NULL,              -- HH:MM
    since   TEXT NOT NULL,              -- 加上这个钟点的时刻，UTC，YYYY-MM-DDTHH:MM:SSZ
    PRIMARY KEY (item_id, time)
);

-- 处理过的「一次」
CREATE TABLE reminder_done (
    item_id  TEXT NOT NULL,
    date     TEXT NOT NULL,             -- YYYY-MM-DD，当地日期
    time     TEXT NOT NULL,             -- HH:MM
    status   TEXT NOT NULL CHECK (status IN ('taken', 'skipped')),
    entry_id INTEGER,                   -- taken 时是记下的那一条；skipped 时是空
    at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    PRIMARY KEY (item_id, date, time)
);
CREATE INDEX idx_reminder_done_entry ON reminder_done(entry_id);

-- 见过的按键和流水号，防止同一件事做两次
CREATE TABLE desk_keys (
    key    TEXT PRIMARY KEY,            -- 按键：'act:' + key；流水号：'rid:' + X-Rid
    result TEXT NOT NULL,               -- 按键：ok / stale / refused；流水号：记下的那一条的 id
    at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
