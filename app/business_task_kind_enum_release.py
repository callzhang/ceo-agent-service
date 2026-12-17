"""Exact Store30.1 to Store30.2: drop the closed record_type/kind enums.

``business.record_type`` and ``tasks.kind`` each had a ``CHECK(... IN (...))``
enumerating every existing kind. Both columns' Python-side writers
(``app/business_storage.py``, ``app/business_candidate_storage.py``,
``app/task_entity_storage.py``) already validate the kind before any insert,
so the DB enum was redundant defense-in-depth, not the only guard. Dropping
it lets a future kind be added (or an unused one removed) without a schema
migration. No row's data changes; only the two CHECK clauses are removed.
"""
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
import json
from pathlib import Path
import sqlite3

from app.current_schema_manifest import current_objects, require_current_pair, schema_objects
from app.state_definitions import state_projection
from app.state_storage import upsert_state
from app.task8_storage import register_task8_functions

SOURCE_STORE_VERSION = "2026-10-30.1"
TARGET_STORE_VERSION = "2026-12-16.1"
EMAIL_VERSION = 54
_REBUILT_TABLES = ("business", "tasks")


@lru_cache(maxsize=1)
def source_objects():
    path = Path(__file__).with_name("schema_fixtures") / "store30_1_email54_catalog.json"
    return tuple(tuple(row) for row in json.loads(path.read_text()))


def _marker(db):
    return db.execute(
        f"select value,updated_at from ({state_projection('service_state')}) where key='store_schema_version'"
    ).fetchone()


def _write_marker(db, version, timestamp):
    upsert_state(
        db, "service_state", {"key": "store_schema_version", "value": version},
        {"value": "json_quote(excluded.value)", "updated_at": "json_quote(?)"},
        update_parameters=(timestamp,),
    )


def _foreign_keys(db):
    return tuple(sorted(tuple(row) for row in db.execute("pragma foreign_key_check")))


def _row_counts(db):
    return {table: db.execute(f"select count(*) from {table}").fetchone()[0] for table in _REBUILT_TABLES}


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def _rebuild(db, *, inverse):
    objects = source_objects() if inverse else current_objects(email_ledger=True)
    before = _row_counts(db)
    stored_columns = {}
    sequences = tuple(db.execute("select rowid,name,seq from sqlite_sequence order by rowid"))
    for table in _REBUILT_TABLES:
        columns = tuple(row[1] for row in db.execute(f"pragma table_xinfo({table})") if row[6] == 0)
        stored_columns[table] = columns
        quoted = ",".join(map(quote, columns))
        db.execute(f"create temp table _kind_release_{table} as select {quoted} from main.{table}")
    for table in _REBUILT_TABLES:
        db.execute(f"drop table main.{table}")
    for want in ("table", "index", "trigger"):
        for kind, name, owner, sql in objects:
            if kind == want and owner in _REBUILT_TABLES:
                db.execute(sql)
    for table in _REBUILT_TABLES:
        columns = stored_columns[table]
        if columns != tuple(row[1] for row in db.execute(f"pragma table_xinfo({table})") if row[6] == 0):
            raise ValueError(f"Business/Task kind enum transition has an unmapped stored {table} column")
        quoted = ",".join(map(quote, columns))
        db.execute(f"insert into main.{table}({quoted}) select {quoted} from temp._kind_release_{table}")
    db.execute("delete from sqlite_sequence")
    db.executemany("insert into sqlite_sequence(rowid,name,seq) values(?,?,?)", sequences)
    for table in _REBUILT_TABLES:
        db.execute(f"drop table temp._kind_release_{table}")
    after = _row_counts(db)
    if before != after:
        raise ValueError("Business/Task kind enum transition changed a row count")


@dataclass
class BusinessTaskKindEnumRelease:
    database_path: Path
    source_marker: tuple
    source_fk: tuple
    published: bool = False

    def _require(self, db, *, source):
        actual = _marker(db)
        if (schema_objects(db) != (source_objects() if source else current_objects(email_ledger=True))
                or (tuple(actual or ()) != self.source_marker if source
                    else actual is None or actual[0] != TARGET_STORE_VERSION)):
            raise ValueError("Business/Task kind enum release requires exact source/target schema and marker")
        if _foreign_keys(db) != self.source_fk:
            raise ValueError("Business/Task kind enum release FK findings changed")

    def _change(self, *, inverse):
        with closing(sqlite3.connect(self.database_path, isolation_level=None)) as db:
            register_task8_functions(db)
            db.execute("pragma foreign_keys=off")
            db.execute("begin immediate")
            try:
                self._require(db, source=not inverse)
                _rebuild(db, inverse=inverse)
                _write_marker(db, *(self.source_marker if inverse
                                     else (TARGET_STORE_VERSION, datetime.now(timezone.utc).isoformat())))
                self._require(db, source=inverse)
                if db.execute("pragma quick_check").fetchone()[0] != "ok":
                    raise ValueError("Business/Task kind enum transition integrity differs")
                db.commit()
                self.published = not inverse
            except BaseException:
                db.rollback()
                raise

    def publish(self):
        self._change(inverse=False)

    def verify_loaded(self):
        require_current_pair(self.database_path)

    def finalize(self):
        self.verify_loaded()

    def rollback(self):
        if self.published:
            self._change(inverse=True)


def prepare_business_task_kind_enum_release(path):
    path = Path(path).resolve()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        register_task8_functions(db)
        db.execute("begin")
        marker = _marker(db)
        if schema_objects(db) != source_objects() or marker is None or marker[0] != SOURCE_STORE_VERSION:
            raise ValueError("Unsupported Store30.1 kind-enum source")
        if db.execute("pragma quick_check").fetchone()[0] != "ok":
            raise ValueError("Business/Task kind enum source integrity differs")
        return BusinessTaskKindEnumRelease(path, tuple(marker), _foreign_keys(db))
