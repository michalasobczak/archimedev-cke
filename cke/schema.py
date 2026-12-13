"""CKE schema: the procedure library and crawler state. Every statement is idempotent."""
DOMAINS = (
    ("cognitive-science", "Cognitive Science"),
    ("logic", "Formal and Informal Logic"),
    ("epistemology", "Epistemology"),
    ("heuristics", "Heuristics"),
    ("metacognition", "Metacognition"),
    ("decision-theory", "Decision Theory"),
    ("problem-solving", "Problem-Solving Methodology"),
    ("basic-reasoning", "Basic Reasoning"),
)

# Domains kept shallow on purpose: their topics are seeded and must not split further.
DOMAIN_DEPTH = {"basic-reasoning": 1}

# Elementary domains allow abstract worked examples (people A/B/C, objects, letters, numbers).
ELEMENTARY_DOMAINS = frozenset({"basic-reasoning"})

# Topics queued under a root whenever a session starts it, as (name, focus).
SEED_TOPICS = {
    "basic-reasoning": (
        ("Counting and tracking", "Count items one by one, keep a running tally, and check the total at the end."),
        ("Ordering and queues", "Put things in order, find first, last and middle, and follow swaps and queue moves."),
        ("Breaking a problem into steps", "Split a task into small steps, do one at a time, and check each before moving on."),
        ("Asking for missing information", "Notice what is unknown, ask one clear question at a time, and check whether the answer changes the result."),
        ("Answering with a question", "Reply with a clarifying question when a request is vague, to find what is really asked."),
        ("Finding mistakes", "Check each step on its own, redo a result another way, and look for a counterexample."),
        ("Comparing and grouping", "Find what is the same and what differs, sort items, and spot the one that does not fit."),
        ("If-then and true or false", "Apply simple rules, negate a statement, chain two rules, and decide who tells the truth."),
        ("Directions and position", "Track left and right after turns, steps forward and back, and whether you return to the start."),
        ("Time and dates", "Work with yesterday and tomorrow, days between dates, and shifts by a week or a month."),
        ("Estimating and sense checks", "Round numbers, compare with an estimate, and check that a result is plausible."),
        ("Writing down what you know", "Note known facts, keep a small state table, and tick items off to avoid losing track."),
    ),
}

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
