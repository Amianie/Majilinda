"""Storage factory.

MAJILINDA_STORE=sqlite     (default) single SQLite file - laptops, Raspberry Pi, tests
MAJILINDA_STORE=firestore  Cloud Firestore - Firebase / Cloud Run deployment

Both backends expose the same methods (see store_sqlite.SqliteStore); service.py
only ever talks to that interface.
"""
from . import config


def connect(path=None):
    if path is None and config.STORE == "firestore":
        from .store_firestore import FirestoreStore
        return FirestoreStore(project=config.GCP_PROJECT or None, database=config.FIRESTORE_DATABASE or None,
                              prefix=config.FIRESTORE_PREFIX)
    from .store_sqlite import SqliteStore
    return SqliteStore(path or config.DB_PATH)


def init(store):
    store.init(config.AREAS)


def rows(cur):
    return [dict(r) for r in cur.fetchall()]
