"""Disk-backed paragraph storage.

Paragraph bodies are tokenised (text runs and person references) and kept in
SQLite rather than in RAM.  Together with a bounded SQLite page cache this
keeps the resident memory of a session independent of the number of
paragraphs: only the (bounded) person/link graph and the handful of rows
currently being rewritten live in memory.
"""

import json
import sqlite3


def render_tokens(tokens, aliases):
    """Render a tokenised paragraph using the current ref -> alias map."""
    parts = []
    for tok in tokens:
        if tok[0] == "t":
            parts.append(tok[1])
        else:
            parts.append(aliases[tok[1]])
    return "".join(parts)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS paragraphs (
    number   INTEGER PRIMARY KEY,
    body     TEXT    NOT NULL,
    text     TEXT    NOT NULL,
    version  INTEGER NOT NULL,
    selected INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS mentions (
    ref       TEXT    NOT NULL,
    paragraph INTEGER NOT NULL,
    PRIMARY KEY (ref, paragraph)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS mentions_paragraph ON mentions (paragraph);
CREATE TEMP TABLE IF NOT EXISTS affected_paragraphs (
    number INTEGER PRIMARY KEY
);
-- Coreference evaluation: one row per uploaded annotation array ...
CREATE TABLE IF NOT EXISTS eval_anno (
    paragraph INTEGER PRIMARY KEY,
    ids       TEXT NOT NULL
);
-- ... and one row per evaluated mention (both sides of its paragraph closed).
-- Mention rows live on disk so resident memory stays independent of the
-- paragraph count; only the (ref, human) cell counts stay in memory.
CREATE TABLE IF NOT EXISTS eval_mentions (
    paragraph INTEGER NOT NULL,
    idx       INTEGER NOT NULL,
    ref       TEXT    NOT NULL,
    human     TEXT    NOT NULL,
    PRIMARY KEY (paragraph, idx)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS eval_mentions_cell
    ON eval_mentions (ref, human, paragraph, idx);
"""


class ParagraphStore:
    """SQLite-backed store for one session."""

    def __init__(self, path):
        self.db = sqlite3.connect(
            path, check_same_thread=False, isolation_level=None, timeout=30.0
        )
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=OFF")
        # ~1 MiB page cache: memory must not scale with paragraph count.
        self.db.execute("PRAGMA cache_size=-1024")
        self.db.execute("PRAGMA temp_store=FILE")
        self.db.execute("PRAGMA busy_timeout=30000")
        self.db.executescript(_SCHEMA)

    def close(self):
        try:
            self.db.close()
        except sqlite3.Error:
            pass

    # ------------------------------------------------------------------ writes

    def add_paragraph(self, number, tokens, text, refs, version=1):
        body = json.dumps(tokens, ensure_ascii=False, separators=(",", ":"))
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute(
                "INSERT INTO paragraphs (number, body, text, version, selected)"
                " VALUES (?, ?, ?, ?, 0)",
                (number, body, text, version),
            )
            for ref in sorted(refs):
                self.db.execute(
                    "INSERT OR IGNORE INTO mentions (ref, paragraph) VALUES (?, ?)",
                    (ref, number),
                )
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def apply_alias_changes(self, changed_refs, aliases, sample_limit=200):
        """Re-render every stored paragraph that uses a ref whose alias moved.

        Each affected paragraph is versioned exactly once per change event and
        is withdrawn from the excerpt.  Returns ``(count, sample_numbers)``
        where *sample_numbers* holds at most *sample_limit* paragraph numbers.
        The return value is deliberately bounded so that a relation change
        touching a large transcript does not materialise every paragraph in
        memory.
        """
        changed_refs = sorted(set(changed_refs))
        if not changed_refs:
            return 0, []
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute("DELETE FROM affected_paragraphs")
            for ref in changed_refs:
                self.db.execute(
                    "INSERT OR IGNORE INTO affected_paragraphs (number)"
                    " SELECT paragraph FROM mentions WHERE ref = ?",
                    (ref,),
                )
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

        updated = 0
        sample = []
        last = -1
        # Page through the affected ids so that transient memory stays bounded
        # even when one relation change touches a huge number of paragraphs.
        while True:
            rows = self.db.execute(
                "SELECT a.number, p.body, p.text FROM affected_paragraphs a"
                " JOIN paragraphs p ON p.number = a.number"
                " WHERE a.number > ? ORDER BY a.number LIMIT 200",
                (last,),
            ).fetchall()
            if not rows:
                break
            last = rows[-1][0]
            pending = []
            for number, body, old_text in rows:
                new_text = render_tokens(json.loads(body), aliases)
                if new_text != old_text:
                    pending.append((new_text, number))
            if pending:
                self.db.execute("BEGIN IMMEDIATE")
                try:
                    for new_text, number in pending:
                        self.db.execute(
                            "UPDATE paragraphs SET version = version + 1,"
                            " selected = 0, text = ? WHERE number = ?",
                            (new_text, number),
                        )
                    self.db.execute("COMMIT")
                except BaseException:
                    self.db.execute("ROLLBACK")
                    raise
                updated += len(pending)
                for _, number in pending:
                    if len(sample) < sample_limit:
                        sample.append(number)
        return updated, sample

    def select(self, number):
        """Mark a paragraph as selected; the caller checks the version."""
        row = self.get(number)
        if row is None:
            raise KeyError(number)
        if not row["selected"]:
            self.db.execute(
                "UPDATE paragraphs SET selected = 1 WHERE number = ?", (number,)
            )
            row["selected"] = True
        return row

    def deselect(self, number):
        row = self.get(number)
        if row is None:
            raise KeyError(number)
        if row["selected"]:
            self.db.execute(
                "UPDATE paragraphs SET selected = 0 WHERE number = ?", (number,)
            )
            row["selected"] = False
        return row

    def clear_selections(self):
        self.db.execute("UPDATE paragraphs SET selected = 0 WHERE selected <> 0")

    # ---------------------------------------------------- coreference support

    def paragraph_refs(self, number):
        """Ordered refs (with duplicates) of a stored paragraph, or None."""
        row = self.db.execute(
            "SELECT body FROM paragraphs WHERE number = ?", (number,)
        ).fetchone()
        if row is None:
            return None
        return [value for kind, value in json.loads(row[0]) if kind == "r"]

    def add_anno(self, paragraph, ids):
        self.db.execute(
            "INSERT INTO eval_anno (paragraph, ids) VALUES (?, ?)",
            (paragraph, json.dumps(ids, separators=(",", ":"))),
        )

    def get_anno(self, paragraph):
        row = self.db.execute(
            "SELECT ids FROM eval_anno WHERE paragraph = ?", (paragraph,)
        ).fetchone()
        return None if row is None else json.loads(row[0])

    def delete_anno_from(self, paragraph):
        self.db.execute("DELETE FROM eval_anno WHERE paragraph >= ?", (paragraph,))

    def add_eval_mentions(self, paragraph, refs, humans):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            for idx, (ref, human) in enumerate(zip(refs, humans), 1):
                self.db.execute(
                    "INSERT INTO eval_mentions (paragraph, idx, ref, human)"
                    " VALUES (?, ?, ?, ?)",
                    (paragraph, idx, ref, str(human)),
                )
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def unmarry_from(self, paragraph, cells):
        """Delete evaluated mentions >= *paragraph*, decrementing *cells*.

        Pages through the rows in bounded batches so that rolling back a long
        tail does not materialise it in memory.
        """
        while True:
            rows = self.db.execute(
                "SELECT paragraph, idx, ref, human FROM eval_mentions"
                " WHERE paragraph >= ? ORDER BY paragraph, idx LIMIT 500",
                (paragraph,),
            ).fetchall()
            if not rows:
                return
            self.db.execute("BEGIN IMMEDIATE")
            try:
                for number, idx, ref, human in rows:
                    self.db.execute(
                        "DELETE FROM eval_mentions"
                        " WHERE paragraph = ? AND idx = ?",
                        (number, idx),
                    )
                    key = (ref, int(human))
                    remaining = cells.get(key, 0) - 1
                    if remaining <= 0:
                        cells.pop(key, None)
                    else:
                        cells[key] = remaining
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def first_mention(self, ref, human):
        """Earliest evaluated (paragraph, idx) of a (ref, human) cell."""
        row = self.db.execute(
            "SELECT paragraph, idx FROM eval_mentions"
            " WHERE ref = ? AND human = ? ORDER BY paragraph, idx LIMIT 1",
            (ref, str(human)),
        ).fetchone()
        return None if row is None else (row[0], row[1])

    # ------------------------------------------------------------------- reads

    def get(self, number):
        cur = self.db.execute(
            "SELECT number, text, version, selected FROM paragraphs WHERE number = ?",
            (number,),
        )
        row = cur.fetchone()
        if row is None:
            return None
        return {
            "number": row[0],
            "text": row[1],
            "version": row[2],
            "selected": bool(row[3]),
        }

    def list_all(self):
        cur = self.db.execute(
            "SELECT number, text, version, selected FROM paragraphs ORDER BY number"
        )
        return [
            {"number": r[0], "text": r[1], "version": r[2], "selected": bool(r[3])}
            for r in cur
        ]

    def selected(self):
        cur = self.db.execute(
            "SELECT number, text, version, selected FROM paragraphs"
            " WHERE selected <> 0 ORDER BY number"
        )
        return [
            {"number": r[0], "text": r[1], "version": r[2], "selected": True}
            for r in cur
        ]
