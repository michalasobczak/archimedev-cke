"""CKE schema: the procedure library and crawler state. Every statement is idempotent."""
DOMAINS = (
    ("cognitive-science", "Cognitive Science"),
    ("logic", "Formal and Informal Logic"),
    ("epistemology", "Epistemology"),
    ("heuristics", "Heuristics"),
    ("metacognition", "Metacognition"),
    ("decision-theory", "Decision Theory"),
    ("problem-solving", "Problem-Solving Methodology"),
)

SQL = """
CREATE TABLE IF NOT EXISTS cke_domains (
 id TEXT PRIMARY KEY, parent_id TEXT REFERENCES cke_domains(id), name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cke_recipes (
 id TEXT PRIMARY KEY, current_revision INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS cke_recipe_versions (
 recipe_id TEXT NOT NULL REFERENCES cke_recipes(id), revision INTEGER NOT NULL,
 document TEXT NOT NULL, content_hash TEXT NOT NULL, created_at TEXT NOT NULL,
 PRIMARY KEY (recipe_id, revision));
CREATE TABLE IF NOT EXISTS cke_validation_records (
 id TEXT PRIMARY KEY, recipe_id TEXT NOT NULL, revision INTEGER NOT NULL,
 experiment_id TEXT NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL,
 FOREIGN KEY (recipe_id, revision) REFERENCES cke_recipe_versions(recipe_id, revision));
CREATE TABLE IF NOT EXISTS cke_settings (
 key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def migrate(db):
    for statement in SQL.split(";"):
        if statement.strip():
            db.execute(statement)
    db.executemany("INSERT OR IGNORE INTO cke_domains(id, name) VALUES (?, ?)", DOMAINS)


CRAWLER_SQL = """
CREATE TABLE IF NOT EXISTS cke_sessions (
 id TEXT PRIMARY KEY, config TEXT NOT NULL, state TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
 calls INTEGER NOT NULL DEFAULT 0, recipes_count INTEGER NOT NULL DEFAULT 0,
 elapsed_s REAL NOT NULL DEFAULT 0, error TEXT, stop_reason TEXT,
 plan TEXT, catalog_offset INTEGER NOT NULL DEFAULT 0, catalog_hash TEXT,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cke_frontier (
 id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES cke_sessions(id),
 domain_id TEXT NOT NULL REFERENCES cke_domains(id), root_id TEXT NOT NULL REFERENCES cke_domains(id),
 parent_id TEXT REFERENCES cke_frontier(id), name TEXT NOT NULL, focus TEXT NOT NULL,
 depth INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
 UNIQUE(session_id, domain_id));
CREATE INDEX IF NOT EXISTS cke_frontier_queue ON cke_frontier(session_id, state, depth);
CREATE TABLE IF NOT EXISTS cke_crawl_operations (
 id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES cke_sessions(id),
 item_id TEXT REFERENCES cke_frontier(id), phase TEXT NOT NULL, status TEXT NOT NULL,
 prompt TEXT NOT NULL, response TEXT, error TEXT, result TEXT,
 duration_s REAL, created_at TEXT NOT NULL, ended_at TEXT);
CREATE TABLE IF NOT EXISTS cke_session_events (
 session_id TEXT NOT NULL REFERENCES cke_sessions(id), seq INTEGER NOT NULL,
 type TEXT NOT NULL, data TEXT NOT NULL, created_at TEXT NOT NULL,
 PRIMARY KEY(session_id, seq));
"""


def migrate_crawler(db):
    for statement in CRAWLER_SQL.split(";"):
        if statement.strip():
            db.execute(statement)
