"""Database connection that works unchanged in both places:

* Local XAMPP MySQL  -> localhost:3306, no SSL, root / no password
* Render + TiDB Cloud -> gateway host:4000, TLS required (PyMySQL preferred,
  pure-Python so it installs cleanly on Render; falls back to
  mysql-connector-python if PyMySQL is absent)

Existing code calls ``conn.cursor(dictionary=True)`` (mysql-connector style).
PyMySQL uses ``cursorclass=DictCursor`` instead, so this module wraps the
PyMySQL connection to accept the ``dictionary=True`` argument.
Credentials come from environment variables (see config.py) so the same
code runs locally and on Render without edits.
"""
import time

try:
    import pymysql
    import pymysql.cursors

    _HAS_PYMYSQL = True
except Exception:  # pragma: no cover - depends on environment
    pymysql = None
    _HAS_PYMYSQL = False

from config import (
    MYSQL_HOST,
    MYSQL_PORT,
    MYSQL_USER,
    MYSQL_PASSWORD,
    MYSQL_DATABASE,
    MYSQL_SSL,
)


class _CompatConnection:
    """Wraps a PyMySQL connection with mysql-connector-style cursor()."""

    def __init__(self, conn):
        self._conn = conn

    def cursor(self, dictionary=False, **kwargs):
        if dictionary:
            return self._conn.cursor(pymysql.cursors.DictCursor)
        return self._conn.cursor()

    def commit(self):
        return self._conn.commit()

    def rollback(self):
        return self._conn.rollback()

    def close(self):
        return self._conn.close()

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _connect_pymysql():
    kwargs = dict(
        host=MYSQL_HOST,
        port=MYSQL_PORT,
        user=MYSQL_USER,
        password=MYSQL_PASSWORD,
        database=MYSQL_DATABASE,
        connect_timeout=15,
        read_timeout=30,
        write_timeout=30,
        autocommit=False,
    )
    if MYSQL_SSL:
        # TiDB Cloud Starter requires TLS (port 4000). PyMySQL only enables
        # SSL when ssl_ca / ssl_verify_* are passed, so always request it;
        # add identity verification when a CA path is supplied (DB_SSL_CA).
        import os

        kwargs["ssl_verify_cert"] = True
        ca = os.environ.get("DB_SSL_CA") or None
        if ca:
            kwargs["ssl_verify_identity"] = True
            kwargs["ssl_ca"] = ca
    return _CompatConnection(pymysql.connect(**kwargs))


def _connect_mysql_connector():
    import mysql.connector

    kwargs = dict(
        host=MYSQL_HOST,
        port=MYSQL_PORT,
        user=MYSQL_USER,
        password=MYSQL_PASSWORD,
        database=MYSQL_DATABASE,
        connection_timeout=15,
    )
    if MYSQL_SSL:
        kwargs["ssl_disabled"] = False
    return mysql.connector.connect(**kwargs)


def get_connection(retries=3):
    """Return a DB connection, retrying briefly (cold TiDB/Render wake-up)."""
    last_error = None
    for attempt in range(retries):
        try:
            if _HAS_PYMYSQL:
                return _connect_pymysql()
            return _connect_mysql_connector()
        except Exception as exc:  # connection refused / TLS / DNS hiccup
            last_error = exc
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
    raise last_error
