-- 005: the last 跳过, however long ago, without reading all of them on every sync
CREATE INDEX idx_reminder_done_skipped ON reminder_done(item_id, at) WHERE status = 'skipped';

-- desk_keys 从这一版起多一种键：'popup:' + 第一张弹窗的 id，值是这一次已经答到第几张弹窗
