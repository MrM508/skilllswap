import pgdb
from flask import current_app, g


def get_db():
    if "db" not in g:
        g.db = pgdb.connect(current_app.config["DB_NAME"], timeout=15)
    return g.db


def close_db(exception=None):
    db = g.pop("db", None)
    if db is not None:
        if exception is not None:
            db.rollback()
        db.close()
