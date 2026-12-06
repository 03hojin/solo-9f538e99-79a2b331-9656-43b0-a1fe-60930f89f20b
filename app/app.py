"""Shared CI build cache with conflict quarantine and maintainer re-verification.

State machine per cache key (rounds):
  round 1 ("normal"):
    empty       -- first upload confirms the digest -> available
    available   -- an upload with a different digest -> quarantined
    quarantined -- downloads blocked; maintainer may open a re-verification
  round >= 2 ("re-verification", opened by a maintainer):
    reverifying -- downloads blocked; restored to available only when TWO
                   DISTINCT workers submit the SAME digest in this round.
                   Old receipts (previous rounds) are rejected.

Corruption handling (e.g. after restoring an older SQLite volume whose BLOBs
were damaged): a stored digest is only a claim. Every decision that serves or
counts a bundle recomputes the bundle's actual SHA-256 and compares it with the
registered digest. Bundles whose actual hash mismatches are never served and
never counted. When no intact copy of a confirmed digest remains, the key is
quarantined with reason ``all_copies_corrupt`` and the web page explains why.

Heavy hashing runs on read connections *outside* write transactions; the write
lock is held only for the short state flip, so verifying one key never blocks
receipts/uploads for other keys. Inside the write lock the scan is repeated for
rows inserted in the meantime, so a same-round bundle arriving during
verification can never be missed. Only the key's current round is inspected:
verification results from old rounds can never change a new round's state.
"""
import hashlib
import io
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timezone

from flask import Flask, jsonify, render_template, request, send_file

DB_PATH = os.environ.get("DB_PATH", "/data/cache.db")
MAINTAINER_TOKEN = os.environ.get("MAINTAINER_TOKEN", "dev-token")
MAX_WAIT_SECONDS = 30

# Quarantine reasons.
Q_CONFLICT = "conflict"                  # same round, different registered digest
Q_ALL_CORRUPT = "all_copies_corrupt"     # every surviving copy fails actual hash check

QUARANTINE_DETAIL = {
    Q_CONFLICT: "同轮出现不同摘要,冲突隔离;可由维护者开启复验。",
    Q_ALL_CORRUPT: "确认摘要的所有现存副本实际 SHA-256 均与登记值不符"
                   "(缓存卷恢复后 ZIP 包体损坏),已隔离并停止下载;"
                   "请维护者开启复验,由两台不同工作器重新提交完好包。",
}

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 256 * 1024 * 1024  # 256 MiB bundle cap

SCHEMA = """
CREATE TABLE IF NOT EXISTS keys (
    cache_key          TEXT PRIMARY KEY,
    round              INTEGER NOT NULL DEFAULT 1,
    state              TEXT NOT NULL DEFAULT 'empty',  -- empty|available|quarantined|reverifying
    digest             TEXT,                            -- confirmed digest when available
    quarantine_reason  TEXT,                            -- conflict|all_copies_corrupt|NULL
    updated_at         TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS receipts (
    token      TEXT PRIMARY KEY,
    cache_key  TEXT NOT NULL,
    worker_id  TEXT NOT NULL,
    round      INTEGER NOT NULL,
    consumed   INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bundles (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    cache_key  TEXT NOT NULL,
    round      INTEGER NOT NULL,
    worker_id  TEXT NOT NULL,
    digest     TEXT NOT NULL,   -- registered digest (only a claim; actual hash is verified)
    size       INTEGER NOT NULL,
    data       BLOB NOT NULL,
    verified   INTEGER NOT NULL DEFAULT 0,  -- 1: actual SHA-256 re-checked and matched
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bundles_key ON bundles(cache_key, round, digest);
"""

MISS_REASONS = {
    "empty": "no_artifact",
    "quarantined": "quarantined",
    "reverifying": "reverifying",
}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    parent = os.path.dirname(DB_PATH)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with get_db() as conn:
        conn.executescript(SCHEMA)
        # Migrate volumes created by older versions of the app in place.
        bundle_cols = {r["name"] for r in conn.execute("PRAGMA table_info(bundles)")}
        if "verified" not in bundle_cols:
            conn.execute("ALTER TABLE bundles ADD COLUMN verified"
                         " INTEGER NOT NULL DEFAULT 0")
        key_cols = {r["name"] for r in conn.execute("PRAGMA table_info(keys)")}
        if "quarantine_reason" not in key_cols:
            conn.execute("ALTER TABLE keys ADD COLUMN quarantine_reason TEXT")
        conn.commit()


def err(status, message, **extra):
    payload = {"error": message}
    payload.update(extra)
    return jsonify(payload), status


def digest_matches(stored_digest, data):
    """The only integrity test that matters: recompute the actual SHA-256."""
    return hashlib.sha256(data).hexdigest() == stored_digest


def scan_copies(conn, cache_key, rnd, digest):
    """Hash every current-round copy registered under ``digest``.

    Returns (scanned_ids, good_workers) where good_workers maps bundle id to
    worker_id for copies whose *actual* SHA-256 matches the registered digest.
    Rows from other rounds are deliberately excluded.
    """
    rows = conn.execute(
        "SELECT id, worker_id, data FROM bundles"
        " WHERE cache_key=? AND round=? AND digest=?",
        (cache_key, rnd, digest)).fetchall()
    scanned, good_workers = set(), {}
    for r in rows:
        scanned.add(r["id"])
        if digest_matches(digest, r["data"]):
            good_workers[r["id"]] = r["worker_id"]
    return scanned, good_workers


def key_payload(row):
    """Public JSON view of a key row."""
    if row is None:
        return {"hit": False, "state": "empty", "miss_reason": "no_artifact",
                "round": None, "digest": None,
                "quarantine_reason": None, "quarantine_detail": None}
    hit = row["state"] == "available"
    cols = row.keys()
    qreason = row["quarantine_reason"] if "quarantine_reason" in cols else None
    return {
        "hit": hit,
        "state": row["state"],
        "miss_reason": None if hit else MISS_REASONS.get(row["state"]),
        "round": row["round"],
        "digest": row["digest"],
        "updated_at": row["updated_at"],
        "quarantine_reason": qreason,
        "quarantine_detail": QUARANTINE_DETAIL.get(qreason) if qreason else None,
    }


def verify_available_key(cache_key):
    """Ensure an ``available`` key still owns an intact copy of its digest.

    The expensive hashing happens on a read connection. A short IMMEDIATE
    transaction then either marks the verified copies or quarantines the key,
    re-scanning rows that arrived while hashing was running. Returns the
    refreshed key row (or None when the key does not exist).
    """
    with get_db() as ro:
        k = ro.execute("SELECT * FROM keys WHERE cache_key=?",
                       (cache_key,)).fetchone()
        if k is None or k["state"] != "available":
            return k
        rnd, digest = k["round"], k["digest"]
        # Fast path: a previously re-checked intact copy already exists.
        marked = ro.execute(
            "SELECT 1 FROM bundles WHERE cache_key=? AND round=? AND digest=?"
            " AND verified=1 LIMIT 1", (cache_key, rnd, digest)).fetchone()
        if marked:
            return k
        scanned_pre, good_pre = scan_copies(ro, cache_key, rnd, digest)

    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        k = conn.execute("SELECT * FROM keys WHERE cache_key=?",
                         (cache_key,)).fetchone()
        # State/round/digest may have moved on while we were hashing; only act
        # when the key is still the same available incarnation.
        if (k is None or k["state"] != "available" or k["round"] != rnd
                or k["digest"] != digest):
            return k
        good = set(good_pre)
        # Re-scan inside the lock, hashing only genuinely new rows, so a
        # same-round upload arriving during verification cannot be missed.
        rows = conn.execute(
            "SELECT id, data FROM bundles WHERE cache_key=? AND round=?"
            " AND digest=?", (cache_key, rnd, digest)).fetchall()
        for r in rows:
            if r["id"] in scanned_pre:
                continue
            if digest_matches(digest, r["data"]):
                good.add(r["id"])
        if good:
            conn.executemany(
                "UPDATE bundles SET verified=1 WHERE id=?",
                [(i,) for i in good])
            return conn.execute("SELECT * FROM keys WHERE cache_key=?",
                                (cache_key,)).fetchone()
        # No intact copy anywhere: quarantine, keeping the confirmed digest so
        # a later intact re-upload of the same digest can restore service.
        conn.execute(
            "UPDATE keys SET state='quarantined',"
            " quarantine_reason=?, updated_at=? WHERE cache_key=?",
            (Q_ALL_CORRUPT, now(), cache_key))
        return conn.execute("SELECT * FROM keys WHERE cache_key=?",
                            (cache_key,)).fetchone()


# ---------------------------------------------------------------- receipts

@app.post("/api/receipts")
def claim_receipt():
    body = request.get_json(silent=True) or request.form
    cache_key = (body.get("cache_key") or "").strip()
    worker_id = (body.get("worker_id") or "").strip()
    if not cache_key or not worker_id:
        return err(400, "cache_key and worker_id are required")
    token = secrets.token_urlsafe(24)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT round FROM keys WHERE cache_key=?",
                           (cache_key,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO keys(cache_key, round, state, updated_at)"
                " VALUES(?, 1, 'empty', ?)", (cache_key, now()))
            rnd = 1
        else:
            rnd = row["round"]
        conn.execute(
            "INSERT INTO receipts(token, cache_key, worker_id, round, created_at)"
            " VALUES(?,?,?,?,?)", (token, cache_key, worker_id, rnd, now()))
    return jsonify({"receipt": token, "cache_key": cache_key,
                    "worker_id": worker_id, "round": rnd})


# ------------------------------------------------------------------ upload

@app.post("/api/upload")
def upload():
    token = request.form.get("receipt", "")
    f = request.files.get("bundle")
    if not token or f is None:
        return err(400, "receipt and bundle file are required")
    data = f.read()
    if not data:
        return err(400, "empty bundle")
    digest = hashlib.sha256(data).hexdigest()

    # Read-only pre-checks and pre-hashing: do this without holding the write
    # lock so other keys can keep claiming receipts and submitting bundles.
    with get_db() as ro:
        r = ro.execute("SELECT * FROM receipts WHERE token=?",
                       (token,)).fetchone()
        if r is None:
            return err(404, "unknown receipt")
        if r["consumed"]:
            return err(409, "receipt already used")
        k = ro.execute("SELECT * FROM keys WHERE cache_key=?",
                       (r["cache_key"],)).fetchone()
        if k is None or r["round"] != k["round"]:
            return err(409, "stale receipt: key moved to a new round",
                       cache_key=r["cache_key"], receipt_round=r["round"],
                       current_round=None if k is None else k["round"])
        cache_key, rnd, worker_id = r["cache_key"], r["round"], r["worker_id"]
        scanned_pre, good_pre = scan_copies(ro, cache_key, rnd, digest)

    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        # Revalidate inside the lock: state may have changed while we waited.
        r = conn.execute("SELECT * FROM receipts WHERE token=?",
                         (token,)).fetchone()
        if r is None:
            return err(404, "unknown receipt")
        if r["consumed"]:
            return err(409, "receipt already used")
        k = conn.execute("SELECT * FROM keys WHERE cache_key=?",
                         (r["cache_key"],)).fetchone()
        if k is None or r["round"] != k["round"]:
            return err(409, "stale receipt: key moved to a new round",
                       cache_key=r["cache_key"], receipt_round=r["round"],
                       current_round=None if k is None else k["round"])

        # The digest is computed from the bytes we just received, so this row
        # is born verified.
        cur = conn.execute(
            "INSERT INTO bundles(cache_key, round, worker_id, digest, size,"
            " data, verified, created_at) VALUES(?,?,?,?,?,?,1,?)",
            (r["cache_key"], r["round"], r["worker_id"], digest, len(data),
             data, now()))
        new_id = cur.lastrowid
        conn.execute("UPDATE receipts SET consumed=1 WHERE token=?", (token,))

        state, confirmed = k["state"], k["digest"]
        new_state, new_digest, new_reason = state, confirmed, k["quarantine_reason"]
        if state in ("empty", "reverifying"):
            if rnd == 1:
                # normal round: first package of a new key becomes downloadable
                new_state, new_digest, new_reason = "available", digest, None
            else:
                # re-verification round: count only copies whose ACTUAL hash
                # matches; need 2 DISTINCT workers for the same digest.
                workers = set(good_pre.values())
                workers.add(worker_id)  # the freshly inserted, verified row
                rows = conn.execute(
                    "SELECT id, worker_id, data FROM bundles"
                    " WHERE cache_key=? AND round=? AND digest=?",
                    (cache_key, rnd, digest)).fetchall()
                for row in rows:
                    # Only rows inserted after the read-phase scan need hashing
                    # under the lock; the new row itself is already accounted.
                    if row["id"] in scanned_pre or row["id"] == new_id:
                        continue
                    if digest_matches(digest, row["data"]):
                        workers.add(row["worker_id"])
                if len(workers) >= 2:
                    new_state, new_digest, new_reason = "available", digest, None
                else:
                    new_state, new_digest = "reverifying", None
        elif state == "available":
            if digest != confirmed:
                # same round, different digest -> quarantine, stop downloads
                new_state, new_digest, new_reason = \
                    "quarantined", None, Q_CONFLICT
            # same digest: one more intact copy, stay available
        elif (state == "quarantined"
              and k["quarantine_reason"] == Q_ALL_CORRUPT
              and confirmed is not None and digest == confirmed):
            # An intact copy of the confirmed digest arrived: the key can be
            # served again, so restore it instead of leaving it buried.
            new_state, new_digest, new_reason = "available", confirmed, None
        # conflict-quarantined keys stay quarantined until a maintainer acts.

        conn.execute(
            "UPDATE keys SET state=?, digest=?, quarantine_reason=?,"
            " updated_at=? WHERE cache_key=?",
            (new_state, new_digest, new_reason, now(), cache_key))

        if new_state == "available":
            # Mark every intact copy of the confirmed digest (this also catches
            # legacy rows that had never been re-hashed).
            _, good_workers = scan_copies(conn, cache_key, rnd, new_digest)
            conn.executemany(
                "UPDATE bundles SET verified=1 WHERE id=?",
                [(i,) for i in good_workers])
        key_row = conn.execute("SELECT * FROM keys WHERE cache_key=?",
                               (cache_key,)).fetchone()

    response = {"cache_key": cache_key, "round": rnd,
                "worker_id": worker_id, "sha256": digest,
                "size": len(data), "state": new_state}
    if new_state == "quarantined":
        response["quarantine_reason"] = key_row["quarantine_reason"]
        response["quarantine_detail"] = QUARANTINE_DETAIL.get(
            key_row["quarantine_reason"])
    return jsonify(response)


# ------------------------------------------------------------------- query

@app.get("/api/keys/<cache_key>")
def query_key(cache_key):
    try:
        wait = min(float(request.args.get("wait", 0) or 0), MAX_WAIT_SECONDS)
    except ValueError:
        return err(400, "wait must be a number of seconds")
    deadline = time.monotonic() + max(wait, 0)
    while True:
        # Cheap when a verified marker already exists; flips to quarantined
        # with an explanatory reason when every copy turns out to be corrupt.
        row = verify_available_key(cache_key)
        payload = key_payload(row)
        payload["cache_key"] = cache_key
        # Only re-verification misses are worth waiting out.
        if payload["state"] != "reverifying" or time.monotonic() >= deadline:
            if payload["hit"]:
                payload["download_url"] = f"/download/{cache_key}"
            return jsonify(payload)
        time.sleep(0.2)


def _key_list_payload(conn):
    rows = conn.execute(
        "SELECT * FROM keys ORDER BY updated_at DESC").fetchall()
    payloads = []
    for r in rows:
        # Lazy integrity check; no hashing at all once markers are present.
        refreshed = verify_available_key(r["cache_key"]) \
            if r["state"] == "available" else r
        p = key_payload(refreshed)
        p["cache_key"] = r["cache_key"]
        payloads.append(p)
    return payloads


@app.get("/api/keys")
def list_keys():
    with get_db() as conn:
        bundles = conn.execute(
            "SELECT cache_key, round, worker_id, digest, size, verified,"
            " created_at FROM bundles ORDER BY id DESC LIMIT 50").fetchall()
        keys = _key_list_payload(conn)
    return jsonify({"keys": keys,
                    "recent_bundles": [dict(b) for b in bundles]})


# ----------------------------------------------------------------- download

@app.get("/download/<cache_key>")
def download(cache_key):
    with get_db() as ro:
        k = ro.execute("SELECT * FROM keys WHERE cache_key=?",
                       (cache_key,)).fetchone()
        if k is None or k["state"] != "available":
            payload = key_payload(k)
            return err(409, "not downloadable",
                       cache_key=cache_key, miss_reason=payload["miss_reason"],
                       quarantine_reason=payload["quarantine_reason"],
                       quarantine_detail=payload["quarantine_detail"])
        rnd, digest = k["round"], k["digest"]
        # Serve an actually-intact copy: try every same-round copy registered
        # under the confirmed digest instead of blindly taking the newest row.
        candidates = ro.execute(
            "SELECT id, data FROM bundles"
            " WHERE cache_key=? AND round=? AND digest=? ORDER BY id",
            (cache_key, rnd, digest)).fetchall()
        chosen, good_ids = None, []
        for c in candidates:
            if digest_matches(digest, c["data"]):
                good_ids.append(c["id"])
                if chosen is None:
                    chosen = c

    if chosen is None:
        # Every surviving copy is corrupt: isolate the key and explain why.
        key_row = verify_available_key(cache_key)
        payload = key_payload(key_row)
        return err(409, "all cached copies of the confirmed digest are corrupt",
                   cache_key=cache_key, miss_reason=payload["miss_reason"],
                   quarantine_reason=payload["quarantine_reason"],
                   quarantine_detail=payload["quarantine_detail"])

    # Persist the verification result in a short write transaction, rechecking
    # that the key did not move (e.g. conflict quarantine) in the meantime.
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        k2 = conn.execute("SELECT * FROM keys WHERE cache_key=?",
                          (cache_key,)).fetchone()
        if (k2 is None or k2["state"] != "available" or k2["round"] != rnd
                or k2["digest"] != digest):
            payload = key_payload(k2)
            return err(409, "not downloadable",
                       cache_key=cache_key, miss_reason=payload["miss_reason"],
                       quarantine_reason=payload["quarantine_reason"],
                       quarantine_detail=payload["quarantine_detail"])
        conn.executemany(
            "UPDATE bundles SET verified=1 WHERE id=?",
            [(i,) for i in good_ids])

    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", cache_key)
    return send_file(io.BytesIO(chosen["data"]),
                     mimetype="application/zip", as_attachment=True,
                     download_name=f"{safe}-{digest[:12]}.zip")


# ---------------------------------------------------------------- re-verify

@app.post("/api/keys/<cache_key>/reverify")
def reverify(cache_key):
    body = request.get_json(silent=True) or request.form
    token = request.headers.get("X-Maintainer-Token") or body.get("token", "")
    if token != MAINTAINER_TOKEN:
        return err(403, "invalid maintainer token")
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        k = conn.execute("SELECT * FROM keys WHERE cache_key=?",
                         (cache_key,)).fetchone()
        if k is None:
            return err(404, "unknown cache key")
        if k["state"] != "quarantined":
            return err(409, "only quarantined keys can be re-verified",
                       state=k["state"])
        conn.execute(
            "UPDATE keys SET round=round+1, state='reverifying', digest=NULL,"
            " quarantine_reason=NULL, updated_at=? WHERE cache_key=?",
            (now(), cache_key))
        rnd = k["round"] + 1
    return jsonify({"cache_key": cache_key, "round": rnd,
                    "state": "reverifying"})


# --------------------------------------------------------------------- page

@app.get("/")
def index():
    with get_db() as conn:
        keys = _key_list_payload(conn)
    return render_template("index.html", keys=keys)


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")),
            threaded=True)
