"""
Tests de database.py.
- Le pool Postgres : une connexion restée au repos est testée avant d'être resservie, et
  remplacée si la base l'a coupée pendant une pause (mise en veille de Neon). Pas de vraie
  base : le pool et les connexions sont simulés.
- L'initialisation, sur une base SQLite temporaire : correction de l'ancien libellé "Glotehlo".
"""
import time

import psycopg2
import pytest

import database


class FakeCursor:
    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        self.connection.pings += 1
        if self.connection.dead:
            raise psycopg2.OperationalError("server closed the connection unexpectedly")


class FakeConnection:
    def __init__(self, dead=False):
        self.dead = dead
        self.pings = 0

    def cursor(self):
        return FakeCursor(self)

    def rollback(self):
        pass

    def commit(self):
        pass


class FakePool:
    def __init__(self, *connections):
        self.idle = list(connections)
        self.discarded = []

    def getconn(self):
        return self.idle.pop(0) if self.idle else FakeConnection()

    def putconn(self, connection, close=False):
        (self.discarded if close else self.idle).append(connection)


@pytest.fixture(autouse=True)
def empty_history(monkeypatch):
    monkeypatch.setattr(database, "_last_returned", database.weakref.WeakKeyDictionary())


def test_recently_returned_connection_is_reused_without_a_ping():
    connection = FakeConnection()
    database._last_returned[connection] = time.monotonic()

    assert database._checkout(FakePool(connection)) is connection
    assert connection.pings == 0


def test_idle_connection_is_pinged_and_kept_when_alive():
    connection = FakeConnection()
    database._last_returned[connection] = time.monotonic() - database._IDLE_CHECK_SECONDS - 1

    assert database._checkout(FakePool(connection)) is connection
    assert connection.pings == 1


def test_idle_connection_closed_by_the_server_is_replaced():
    dead = FakeConnection(dead=True)
    database._last_returned[dead] = time.monotonic() - database._IDLE_CHECK_SECONDS - 1
    pool = FakePool(dead)

    fresh = database._checkout(pool)

    assert fresh is not dead
    assert pool.discarded == [dead]


def test_returning_a_connection_records_when():
    connection = FakeConnection()
    pool = FakePool()

    with database._PostgresConnection(connection, pool):
        pass

    assert pool.idle == [connection]
    assert time.monotonic() - database._last_returned[connection] < 1


def test_initialize_database_fixes_the_old_glotelho_label(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "IS_POSTGRES", False)
    monkeypatch.setattr(database, "DATABASE_PATH", str(tmp_path / "shopwise.db"))
    database.initialize_database()
    with database.get_connection() as connection:
        connection.execute("INSERT INTO articles (productURL, source) VALUES (?, ?)", ("https://a", "Glotehlo"))
        connection.execute("INSERT INTO articles (productURL, source) VALUES (?, ?)", ("https://b", "Amazon"))
        connection.execute(
            "INSERT INTO favorites (email, productURL, source) VALUES (?, ?, ?)", ("a@b.c", "https://a", "Glotehlo")
        )

    database.initialize_database()

    with database.get_connection() as connection:
        articles = {r["productURL"]: r["source"] for r in connection.execute("SELECT productURL, source FROM articles")}
        favorite = connection.execute("SELECT source FROM favorites").fetchone()["source"]
    assert articles == {"https://a": "Glotelho", "https://b": "Amazon"}
    assert favorite == "Glotelho"
