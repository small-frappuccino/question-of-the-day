BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS guilds (
    id TEXT PRIMARY KEY,
    hour INTEGER,
    minute INTEGER,
    active_deck TEXT NOT NULL DEFAULT 'default',
    suppressed_slot TEXT
);
CREATE TABLE IF NOT EXISTS roles (
    guild TEXT NOT NULL REFERENCES guilds(id),
    role TEXT NOT NULL,
    PRIMARY KEY (guild, role)
);
CREATE TABLE IF NOT EXISTS decks (
    guild TEXT NOT NULL REFERENCES guilds(id),
    key TEXT NOT NULL,
    name TEXT NOT NULL,
    channel TEXT,
    enabled INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (guild, key)
);
CREATE TABLE IF NOT EXISTS questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild TEXT NOT NULL,
    deck TEXT NOT NULL,
    position INTEGER NOT NULL,
    body TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('draft','ready','disabled','reserved','used')),
    actor TEXT NOT NULL,
    used_at TEXT,
    FOREIGN KEY (guild, deck) REFERENCES decks(guild, key)
);
CREATE INDEX IF NOT EXISTS question_order ON questions(guild, deck, position, id);
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild TEXT NOT NULL REFERENCES guilds(id),
    deck TEXT NOT NULL,
    deck_name TEXT NOT NULL,
    question INTEGER NOT NULL,
    display_id INTEGER NOT NULL,
    body TEXT NOT NULL,
    remaining INTEGER NOT NULL,
    channel TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('scheduled','manual','outside')),
    slot TEXT,
    status TEXT NOT NULL CHECK (status IN (
        'queued','sending','thread','current','previous','archiving','archived','missing'
    )),
    previous_at TEXT NOT NULL,
    archive_at TEXT NOT NULL,
    message TEXT,
    thread TEXT,
    archive_cursor TEXT,
    archive_cutoff TEXT,
    UNIQUE (guild, slot),
    UNIQUE (guild, message)
);
CREATE INDEX IF NOT EXISTS post_lifecycle ON posts(guild, status, id);
CREATE TABLE IF NOT EXISTS snapshots (
    post INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    message TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (post, message)
);
CREATE TABLE IF NOT EXISTS collected (
    guild TEXT NOT NULL REFERENCES guilds(id),
    message TEXT NOT NULL,
    channel TEXT NOT NULL,
    author TEXT NOT NULL,
    created_at TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    PRIMARY KEY (guild, message)
);
PRAGMA user_version = 1;
COMMIT;
