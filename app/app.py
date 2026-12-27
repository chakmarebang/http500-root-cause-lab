import json
import logging
import os
import time
import traceback
import uuid
from contextlib import contextmanager
from threading import BoundedSemaphore

import psycopg2
from psycopg2 import pool
from psycopg2.pool import PoolError
from flask import Flask, g, jsonify, request
from werkzeug.exceptions import HTTPException, ServiceUnavailable

app = Flask(__name__)

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("root-cause-lab")

DB_CONFIG = {
    "host": os.getenv("DATABASE_HOST", "db"),
    "dbname": os.getenv("DATABASE_NAME", "labdb"),
    "user": os.getenv("DATABASE_USER", "labuser"),
    "password": os.getenv("DATABASE_PASSWORD", "lab-only-password"),
    "connect_timeout": 3,
    "application_name": "http500-root-cause-lab",
}
POOL_SIZE = max(1, int(os.getenv("DB_POOL_SIZE", "2")))
POOL_WAIT_SECONDS = max(0.1, float(os.getenv("DB_POOL_WAIT_SECONDS", "0.5")))
DEBUG_ERRORS = os.getenv("EXPOSE_DEBUG_ERRORS", "0").lower() in {"1", "true", "yes"}
LAB_FAULTS_ENABLED = os.getenv("LAB_FAULTS_ENABLED", "1").lower() in {"1", "true", "yes"}

connection_pool = pool.ThreadedConnectionPool(1, POOL_SIZE, **DB_CONFIG)
pool_slots = BoundedSemaphore(POOL_SIZE)


class PoolWaitTimeout(Exception):
    """Raised when the lab's deliberately small DB pool is fully occupied."""


@contextmanager
def db_connection():
    acquired = pool_slots.acquire(timeout=POOL_WAIT_SECONDS)
    if not acquired:
        raise PoolWaitTimeout("Database connection pool wait limit reached")

    conn = None
    try:
        conn = connection_pool.getconn()
        yield conn
    except PoolError as exc:
        raise PoolWaitTimeout("Database connection pool is exhausted") from exc
    except Exception:
        if conn is not None:
            conn.rollback()  # Return a clean transaction state after a failed query.
        raise
    finally:
        if conn is not None:
            connection_pool.putconn(conn)
        pool_slots.release()


def log_event(event, **fields):
    payload = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "event": event,
        "request_id": getattr(g, "request_id", "startup"),
        "method": request.method if request else None,
        "path": request.path if request else None,
    }
    payload.update(fields)
    logger.info(json.dumps(payload, default=str))


@app.before_request
def assign_request_id():
    # The proxy supplies this ID. A UUID fallback keeps direct app requests traceable.
    g.request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
    g.started_at = time.monotonic()


@app.after_request
def add_response_headers(response):
    response.headers["X-Request-ID"] = getattr(g, "request_id", "unknown")
    elapsed_ms = round((time.monotonic() - getattr(g, "started_at", time.monotonic())) * 1000, 2)
    log_event("request_complete", status=response.status_code, duration_ms=elapsed_ms)
    return response


def faults_enabled():
    if not LAB_FAULTS_ENABLED:
        return jsonify({"error": "Lab fault routes are disabled"}), 404
    return None


@app.get("/health/live")
def liveness():
    return jsonify({"status": "alive"})


@app.get("/health/ready")
def readiness():
    try:
        with db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        return jsonify({"status": "ready", "database": "ok"})
    except Exception as exc:
        log_event("readiness_failed", error_type=type(exc).__name__, error=str(exc))
        return jsonify({"status": "not_ready", "dependency": "database"}), 503


@app.get("/api/items")
def items():
    with db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, name FROM demo_items ORDER BY id")
            rows = cur.fetchall()
    return jsonify([{"id": row[0], "name": row[1]} for row in rows])


@app.get("/lab/fault/exception")
def fault_exception():
    blocked = faults_enabled()
    if blocked:
        return blocked
    raise RuntimeError("Simulated unhandled application exception")


@app.get("/lab/fault/db")
def fault_database():
    blocked = faults_enabled()
    if blocked:
        return blocked
    with db_connection() as conn:
        with conn.cursor() as cur:
            # Deliberately references a table that does not exist in this lab.
            cur.execute("SELECT * FROM lab_table_that_does_not_exist")
            cur.fetchall()
    return jsonify({"unexpected": "query succeeded"})


@app.get("/lab/fault/db-hold")
def fault_db_hold():
    blocked = faults_enabled()
    if blocked:
        return blocked
    try:
        seconds = float(request.args.get("seconds", "1.5"))
    except ValueError:
        return jsonify({"error": "seconds must be numeric"}), 400
    seconds = min(max(seconds, 0.1), 5.0)  # Hard cap: safe, bounded lab workload.
    with db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
        log_event("db_connection_held", hold_seconds=seconds, pool_size=POOL_SIZE)
        time.sleep(seconds)
    return jsonify({"status": "completed", "held_seconds": seconds})


@app.get("/lab/fault/slow")
def fault_slow():
    blocked = faults_enabled()
    if blocked:
        return blocked
    try:
        seconds = float(request.args.get("seconds", "4"))
    except ValueError:
        return jsonify({"error": "seconds must be numeric"}), 400
    seconds = min(max(seconds, 0.1), 5.0)  # Hard cap: safe, bounded lab workload.
    time.sleep(seconds)
    return jsonify({"status": "completed", "slept_seconds": seconds})


@app.get("/lab/fault/503")
def fault_503():
    blocked = faults_enabled()
    if blocked:
        return blocked
    return jsonify({"error": "Simulated dependency maintenance"}), 503


@app.get("/lab/fault/debug-leak")
def fault_debug_leak():
    blocked = faults_enabled()
    if blocked:
        return blocked
    try:
        raise RuntimeError("Simulated internal exception; no real secret is used")
    except RuntimeError as exc:
        log_event("debug_leak_demo", error_type=type(exc).__name__)
        body = {"error": "Internal Server Error"}
        if DEBUG_ERRORS:
            body["debug"] = {
                "exception": type(exc).__name__,
                "message": str(exc),
                "traceback": traceback.format_exc(),
                "note": "Training-only disclosure. Never expose stack traces in production.",
            }
        return jsonify(body), 500


@app.errorhandler(PoolWaitTimeout)
def handle_pool_timeout(exc):
    log_event("db_pool_timeout", error=str(exc), pool_size=POOL_SIZE)
    return jsonify({"error": "Service temporarily busy", "request_id": g.request_id}), 503


@app.errorhandler(Exception)
def handle_unexpected_exception(exc):
    if isinstance(exc, HTTPException):
        return exc

    log_event(
        "unhandled_exception",
        error_type=type(exc).__name__,
        error=str(exc),
        traceback=traceback.format_exc(),
    )
    body = {"error": "Internal Server Error", "request_id": g.request_id}
    if DEBUG_ERRORS:
        body["debug"] = {
            "exception": type(exc).__name__,
            "message": str(exc),
            "traceback": traceback.format_exc(),
            "note": "Training-only disclosure. Set EXPOSE_DEBUG_ERRORS=0 for the blue-team fix.",
        }
    return jsonify(body), 500


# Startup schema is intentionally simple and idempotent.
startup_conn = connection_pool.getconn()
try:
    with startup_conn.cursor() as startup_cur:
        startup_cur.execute(
            "CREATE TABLE IF NOT EXISTS demo_items ("
            "id SERIAL PRIMARY KEY, name TEXT NOT NULL UNIQUE)"
        )
        startup_cur.execute(
            "INSERT INTO demo_items (name) VALUES (%s) ON CONFLICT (name) DO NOTHING",
            ("example-item",),
        )
    startup_conn.commit()
except Exception:
    startup_conn.rollback()
    raise
finally:
    connection_pool.putconn(startup_conn)
