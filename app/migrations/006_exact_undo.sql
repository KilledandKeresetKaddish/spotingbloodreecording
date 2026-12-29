-- 006: an undo puts back exactly what was there

-- 删掉的记录留 10 分钟。撤销时原样放回：同一个 id、写下的时刻、它答的那一次提醒
CREATE TABLE deleted_entries (
    id       INTEGER PRIMARY KEY,  -- 那条记录的 id
    item_id  TEXT NOT NULL,
    entry    TEXT NOT NULL,        -- entries 里的整行，JSON
    done     TEXT NOT NULL,        -- reminder_done 里指着它的行，JSON
    settings TEXT NOT NULL,        -- 删的时候这个项目的 remind_every、remind_from、remind_after，JSON
    at       TEXT NOT NULL         -- 删掉的时刻，UTC
);

-- 一条记录改过几次。撤销只撤没被别处动过的
ALTER TABLE entries ADD COLUMN edits INTEGER NOT NULL DEFAULT 0;

-- 每一下「不吃」自己的号。撤销认号，不认时间：同一秒里可以有两下
ALTER TABLE reminder_done ADD COLUMN op TEXT;

-- 这个库自己的记号，写进导出文件。记录的 id 只在发它的那个库里有意义：
-- 还原时，只有这个库自己导出的文件，才让删掉的记录回到原来的 id 上
CREATE TABLE origin (id TEXT NOT NULL);
INSERT INTO origin VALUES (lower(hex(randomblob(8))));
