"""SQLite drafts with ownership, optimistic concurrency and bounded retention."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path


class Conflict(Exception):
    pass


class NotFound(Exception):
    pass


def fingerprint(payload: dict) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS drafts (
                    id TEXT PRIMARY KEY, tenant TEXT NOT NULL, doctor TEXT NOT NULL,
                    revision INTEGER NOT NULL, expires REAL NOT NULL, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS operations (
                    tenant TEXT NOT NULL, doctor TEXT NOT NULL, key TEXT NOT NULL,
                    fingerprint TEXT NOT NULL, draft TEXT NOT NULL REFERENCES drafts(id) ON DELETE CASCADE,
                    PRIMARY KEY(tenant, doctor, key));
                CREATE TABLE IF NOT EXISTS audit (
                    id INTEGER PRIMARY KEY, at REAL NOT NULL, tenant TEXT NOT NULL,
                    doctor TEXT NOT NULL, draft TEXT NOT NULL, action TEXT NOT NULL,
                    revision INTEGER NOT NULL, metrics TEXT NOT NULL DEFAULT '{}');
            ''')
            if 'metrics' not in {row['name'] for row in db.execute('PRAGMA table_info(audit)')}:
                db.execute("ALTER TABLE audit ADD COLUMN metrics TEXT NOT NULL DEFAULT '{}'")
        os.chmod(self.path, 0o600)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA secure_delete=ON')
        return db

    def cleanup(self):
        with self.connect() as db:
            db.execute('DELETE FROM drafts WHERE expires <= ?', (time.time(),))
            # Metadata audit is bounded too; no body/transcript/labels in this table.
            db.execute('DELETE FROM audit WHERE at < ?', (time.time() - 365 * 86400,))

    def get(self, owner: tuple[str, str], draft_id: str) -> dict:
        self.cleanup()
        with self.connect() as db:
            row = db.execute('SELECT data FROM drafts WHERE id=? AND tenant=? AND doctor=?',
                             (draft_id, *owner)).fetchone()
        if row is None:
            raise NotFound('草稿不存在或已过期')
        return json.loads(row['data'])

    def list(self, owner: tuple[str, str]) -> list[dict]:
        self.cleanup()
        with self.connect() as db:
            rows = db.execute('SELECT data FROM drafts WHERE tenant=? AND doctor=? ORDER BY rowid DESC LIMIT 100', owner).fetchall()
        return [{k: data[k] for k in ('draft_id', 'case_label', 'revision', 'state', 'updated_at', 'expires_at')}
                for data in (json.loads(row['data']) for row in rows)]

    def replay(self, owner, key, payload_hash):
        self.cleanup()
        with self.connect() as db:
            row = db.execute('SELECT fingerprint,draft FROM operations WHERE tenant=? AND doctor=? AND key=?', (*owner, key)).fetchone()
        if row:
            if row['fingerprint'] != payload_hash:
                raise Conflict('同一请求编号不能用于不同内容')
            return self.get(owner, row['draft'])
        return None

    def save(self, owner, record: dict, expected: int | None, key: str, payload_hash: str, action: str) -> dict:
        self.cleanup()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT fingerprint,draft FROM operations WHERE tenant=? AND doctor=? AND key=?', (*owner, key)).fetchone()
            if previous:
                if previous['fingerprint'] != payload_hash:
                    raise Conflict('同一请求编号不能用于不同内容')
                return json.loads(db.execute('SELECT data FROM drafts WHERE id=?', (previous['draft'],)).fetchone()['data'])
            data = json.dumps(record, ensure_ascii=False, allow_nan=False)
            if expected is None:
                db.execute('INSERT INTO drafts VALUES (?,?,?,?,?,?)',
                           (record['draft_id'], *owner, record['revision'], record['expires_at'], data))
            else:
                result = db.execute('UPDATE drafts SET revision=?,expires=?,data=? WHERE id=? AND tenant=? AND doctor=? AND revision=?',
                                    (record['revision'], record['expires_at'], data, record['draft_id'], *owner, expected))
                if result.rowcount != 1:
                    raise Conflict('草稿已变化；请重新加载后再操作')
            db.execute('INSERT INTO operations VALUES (?,?,?,?,?)', (*owner, key, payload_hash, record['draft_id']))
            db.execute('INSERT INTO audit(at,tenant,doctor,draft,action,revision,metrics) VALUES (?,?,?,?,?,?,?)',
                       (time.time(), *owner, record['draft_id'], action, record['revision'], json.dumps(record.get('metrics', {}))))
        return record

    def audit(self, owner):
        with self.connect() as db:
            return [dict(row) for row in db.execute('SELECT at,draft,action,revision,metrics FROM audit WHERE tenant=? AND doctor=? ORDER BY id DESC LIMIT 1000', owner)]

    def delete(self, owner, draft_id):
        with self.connect() as db:
            row = db.execute('SELECT revision FROM drafts WHERE id=? AND tenant=? AND doctor=?', (draft_id, *owner)).fetchone()
            if row:
                db.execute('INSERT INTO audit(at,tenant,doctor,draft,action,revision) VALUES (?,?,?,?,?,?)',
                           (time.time(), *owner, draft_id, 'delete', row['revision']))
                db.execute('DELETE FROM drafts WHERE id=? AND tenant=? AND doctor=?', (draft_id, *owner))
