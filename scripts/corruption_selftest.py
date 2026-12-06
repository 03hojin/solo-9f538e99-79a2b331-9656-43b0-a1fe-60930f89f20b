#!/usr/bin/env python3
"""Corruption-recovery end-to-end tests.

Simulates restoring an old SQLite volume whose BLOBs have been damaged:
uploads run normally, then the server is stopped and bundle rows are tampered
through a *separate* SQLite connection (digest column kept, data replaced,
verified flag reset), after which the server is restarted against the same
database file.

Covers:
  1. query / download / counting recompute the ACTUAL SHA-256 of each copy;
  2. an intact sibling copy keeps the key downloadable (fail-over to good copy);
  3. when every copy is corrupt the key is quarantined with an explanatory
     reason on the JSON API and the web page;
  4. re-verification counts only actually-intact copies and needs two distinct
     workers; old-round verification results never change new-round state;
  5. a same-round bundle uploaded *during* verification is not missed;
  6. verifying one key never blocks receipts/uploads for other keys.

Run: python3 scripts/corruption_selftest.py
"""
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN = "test-maintainer-token"
PORT = 18732

passed = 0


def check(name, cond, detail=""):
    global passed
    if not cond:
        print(f"FAIL  {name}  {detail}")
        sys.exit(1)
    passed += 1
    print(f"ok    {name}")


def make_zip(marker):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("assets/app.js", f"/* build {marker} */ console.log('{marker}');")
    return buf.getvalue()


class Client:
    def __init__(self, base):
        self.base = base

    def req(self, method, path, body=None, headers=None, expect=None, timeout=35):
        data = None
        hdrs = dict(headers or {})
        if isinstance(body, (dict, list)):
            data = json.dumps(body).encode()
            hdrs["Content-Type"] = "application/json"
        elif isinstance(body, bytes):
            data = body
        r = urllib.request.Request(self.base + path, data=data, headers=hdrs,
                                   method=method)
        try:
            with urllib.request.urlopen(r, timeout=timeout) as resp:
                status, raw = resp.status, resp.read()
                ctype = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read()
            ctype = e.headers.get("Content-Type", "")
        if expect is not None:
            check(f"{method} {path} -> {expect}", status == expect,
                  f"got {status}: {raw[:200]}")
        if "application/json" in ctype:
            return status, json.loads(raw)
        return status, raw

    def receipt(self, key, worker):
        _, d = self.req("POST", "/api/receipts",
                        {"cache_key": key, "worker_id": worker}, expect=200)
        return d["receipt"]

    def upload(self, receipt, blob, expect=200):
        boundary = "----corruptboundary"
        parts = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"receipt\"\r\n\r\n{receipt}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"bundle\"; filename=\"b.zip\"\r\n"
            f"Content-Type: application/zip\r\n\r\n"
        ).encode() + blob + f"\r\n--{boundary}--\r\n".encode()
        return self.req("POST", "/api/upload", body=parts,
                        headers={"Content-Type":
                                 f"multipart/form-data; boundary={boundary}"},
                        expect=expect)

    def reverify(self, key):
        return self.req("POST", f"/api/keys/{key}/reverify",
                        {"token": TOKEN}, expect=200)


class Server:
    def __init__(self, db_path):
        self.db_path = db_path
        self.proc = None

    def start(self):
        env = dict(os.environ, DB_PATH=self.db_path, PORT=str(PORT),
                   MAINTAINER_TOKEN=TOKEN)
        self.proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "app", "app.py")],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        base = f"http://127.0.0.1:{PORT}"
        c = Client(base)
        for _ in range(100):
            try:
                c.req("GET", "/api/keys")
                return c
            except Exception:
                time.sleep(0.1)
        raise RuntimeError("server did not start")

    def stop(self):
        self.proc.terminate()
        self.proc.wait(timeout=5)
        self.proc = None


def tamper(db_path, sql, params=()):
    """Write through a separate connection, like an offline volume restore."""
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def corrupt_bundle(db_path, bundle_id):
    # Damage bytes in place but keep the BLOB size, as real volume corruption
    # does not shrink the file: flip the first byte and reset verification.
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        row = conn.execute("SELECT data FROM bundles WHERE id=?",
                           (bundle_id,)).fetchone()
        original = row[0]
        flipped = bytes([original[0] ^ 0xFF]) + bytes(original[1:])
        conn.execute("UPDATE bundles SET data=?, verified=0 WHERE id=?",
                     (flipped, bundle_id))
        conn.commit()
    finally:
        conn.close()


def set_key(db_path, cache_key, state, digest=None, reason=None):
    tamper(db_path,
           "UPDATE keys SET state=?, digest=?, quarantine_reason=?,"
           " updated_at=? WHERE cache_key=?",
           (state, digest, reason, "2026-01-01T00:00:00+00:00", cache_key))


def fetch_ids(db_path, key, rnd, digest):
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        return [r[0] for r in conn.execute(
            "SELECT id FROM bundles WHERE cache_key=? AND round=? AND digest=?",
            (key, rnd, digest))]
    finally:
        conn.close()


def main():
    tmp = tempfile.mkdtemp(prefix="cache-corrupt-")
    db_path = os.path.join(tmp, "cache.db")
    srv = Server(db_path)
    c = srv.start()
    try:
        v1, v2 = make_zip("v1"), make_zip("v2")
        d1 = hashlib.sha256(v1).hexdigest()
        key = "legacy-frontend"

        # ---- build a normal round-1 history with two identical copies ------
        c.upload(c.receipt(key, "worker-a"), v1)
        c.upload(c.receipt(key, "worker-b"), v1)
        _, q = c.req("GET", f"/api/keys/{key}")
        check("修复前:键 available 且命中", q["hit"] and q["digest"] == d1, q)

        # simulate an old-volume restore: schema migrated, rows reset/unverified
        srv.stop()
        ids = fetch_ids(db_path, key, 1, d1)
        check("轮内有两份副本", len(ids) == 2, ids)
        first_id, second_id = ids
        # only the newest copy is damaged; the other copy stays intact
        corrupt_bundle(db_path, second_id)
        c = srv.start()  # restart applies the schema migration in place

        # ---- 场景 1:坏副本命中时自动换用好副本 ----------------------------
        _, q = c.req("GET", f"/api/keys/{key}")
        check("存在好副本时查询仍命中", q["hit"] is True, q)
        _, body = c.req("GET", f"/download/{key}", expect=200)
        check("下载自动换到完好副本,实际 SHA-256 正确",
              hashlib.sha256(body).hexdigest() == d1)
        conn = sqlite3.connect(db_path)
        verified = {r[0]: r[1] for r in conn.execute(
            "SELECT id, verified FROM bundles WHERE cache_key=?", (key,))}
        conn.close()
        check("完好副本被打验证标记、坏副本不被标记",
              verified[first_id] == 1 and verified[second_id] == 0, verified)

        # ---- 场景 2:全部损坏 -> 隔离并说明原因 ----------------------------
        srv.stop()
        corrupt_bundle(db_path, first_id)  # now every copy is corrupt
        c = srv.start()

        _, q = c.req("GET", f"/api/keys/{key}")
        check("全损后查询未命中且隔离", q["hit"] is False
              and q["state"] == "quarantined"
              and q["quarantine_reason"] == "all_copies_corrupt", q)
        check("查询带中文隔离说明", q["quarantine_detail"] and "SHA-256" in q["quarantine_detail"], q)
        _, dl = c.req("GET", f"/download/{key}", expect=409)
        check("全损后下载 409 且带原因",
              dl["quarantine_reason"] == "all_copies_corrupt", dl)
        _, listing = c.req("GET", "/api/keys")
        row = next(k for k in listing["keys"] if k["cache_key"] == key)
        check("列表接口同样反映隔离原因",
              row["state"] == "quarantined"
              and row["quarantine_reason"] == "all_copies_corrupt", row)
        _, page = c.req("GET", "/")
        check("网页包含全损隔离文案",
              "现存副本全部损坏" in page.decode() and key in page.decode())

        # 同摘要的完好新包入库 -> 自动恢复(核对期间新包不漏)
        c.upload(c.receipt(key, "worker-c"), v1)
        _, q = c.req("GET", f"/api/keys/{key}")
        check("完好同摘要新包入库即恢复下载", q["hit"] is True, q)
        _, body = c.req("GET", f"/download/{key}", expect=200)
        check("恢复后下载内容 SHA-256 正确",
              hashlib.sha256(body).hexdigest() == d1)

        # ---- 场景 3:复验只给实际哈希相符的包计票 --------------------------
        # 先制造一次冲突隔离,再开复验轮
        c.upload(c.receipt(key, "worker-d"), v2)
        _, q = c.req("GET", f"/api/keys/{key}")
        check("不同摘要 -> 冲突隔离(原因与损坏隔离区分)",
              q["state"] == "quarantined"
              and q["quarantine_reason"] == "conflict", q)
        _, rv = c.reverify(key)
        check("维护者开启复验", rv["state"] == "reverifying" and rv["round"] == 2, rv)

        # 两台工作器先交完好包 -> 恢复
        c.upload(c.receipt(key, "worker-a"), v1)
        c.upload(c.receipt(key, "worker-b"), v1)
        _, q = c.req("GET", f"/api/keys/{key}")
        check("两台不同工作器同摘要 -> 恢复", q["hit"] is True, q)

        # 模拟又一次旧卷恢复,复验轮的包被损坏
        srv.stop()
        r2_ids = fetch_ids(db_path, key, 2, d1)
        check("复验轮有两份副本", len(r2_ids) == 2, r2_ids)
        # 损坏 worker-a 那份,只剩 worker-b 的完好副本
        corrupt_bundle(db_path, r2_ids[0])
        # 直接置回复验进行中(等价于恢复到复验中途的旧卷快照)
        set_key(db_path, key, "reverifying", digest=None)
        c = srv.start()

        # worker-a 重新交完好包:与幸存的 worker-b 完好副本凑齐两台 -> 恢复
        c.upload(c.receipt(key, "worker-a"), v1)
        _, q = c.req("GET", f"/api/keys/{key}")
        check("一台幸存完好副本 + 一台新提交(不同工作器)-> 恢复",
              q["hit"] is True and q["digest"] == d1, q)

        # 回到复验中途,这次把所有现存副本都损坏 -> 没有任何有效票
        srv.stop()
        for bid in r2_ids:
            corrupt_bundle(db_path, bid)
        set_key(db_path, key, "reverifying", digest=None)
        c = srv.start()
        c.upload(c.receipt(key, "worker-a"), v1)
        _, q = c.req("GET", f"/api/keys/{key}")
        check("旧损坏包不计票:仅 1 台有效提交不恢复",
              q["state"] == "reverifying", q)

        # 同一工作器再交一次也不计数(原有规则)
        c.upload(c.receipt(key, "worker-a"), v1)
        _, q = c.req("GET", f"/api/keys/{key}")
        check("同一工作器重复提交不计数", q["state"] == "reverifying", q)

        # 第二台不同工作器交完好包 -> 恢复
        c.upload(c.receipt(key, "worker-e"), v1)
        _, q = c.req("GET", f"/api/keys/{key}")
        check("第二台不同工作器完好包 -> 恢复", q["hit"] is True and q["digest"] == d1, q)
        _, body = c.req("GET", f"/download/{key}", expect=200)
        check("复验恢复后下载实际哈希正确",
              hashlib.sha256(body).hexdigest() == d1)

        # ---- 场景 4:旧轮校验结果不得更改新轮状态 --------------------------
        c.upload(c.receipt(key, "worker-f"), v2)
        c.reverify(key)  # round 3
        c.upload(c.receipt(key, "worker-x"), v2)
        c.upload(c.receipt(key, "worker-y"), v2)
        _, q = c.req("GET", f"/api/keys/{key}")
        check("第三轮以 v2 恢复", q["hit"] is True
              and q["digest"] == hashlib.sha256(v2).hexdigest(), q)
        srv.stop()
        for bid in r2_ids:  # damage every round-2 copy
            corrupt_bundle(db_path, bid)
        c = srv.start()
        _, q = c.req("GET", f"/api/keys/{key}")
        check("旧轮(第2轮)包损坏不影响新轮(第3轮)状态", q["hit"] is True
              and q["round"] == 3, q)
        _, body = c.req("GET", f"/download/{key}", expect=200)
        check("新轮下载仍为 v2", hashlib.sha256(body).hexdigest()
              == hashlib.sha256(v2).hexdigest())

        # ---- 场景 5:核对期间同轮新包入库不能漏 ----------------------------
        # 128 MiB keeps the integrity scan busy long enough to overlap an
        # upload deterministically. Tamper through a separate connection while
        # the server keeps running: from the app's point of view this is the
        # same situation as a restored volume (verified=0, actual hash off).
        big = os.urandom(128 * 1024 * 1024)
        big_digest = hashlib.sha256(big).hexdigest()
        bkey = "big-asset"
        c.upload(c.receipt(bkey, "worker-a"), big)
        big_ids = fetch_ids(db_path, bkey, 1, big_digest)
        corrupt_bundle(db_path, big_ids[0])

        holder = {}
        t0 = time.monotonic()

        def slow_query():
            holder["res"] = c.req("GET", f"/api/keys/{bkey}", timeout=60)

        th = threading.Thread(target=slow_query)
        th.start()
        time.sleep(0.5)  # let the integrity scan start hashing the 128 MiB blob
        # concurrent same-round upload of an intact copy while verification runs
        c.upload(c.receipt(bkey, "worker-b"), big)
        th.join(timeout=60)
        # Both serializations are legal: either the in-lock re-scan sees the new
        # row (stays available), or quarantine lands first and the upload's
        # intact-copy rule restores the key. The invariant is that the new
        # bundle is never lost: the key ends up downloadable.
        check("核对期间交包:请求正常返回", holder["res"][0] == 200, holder.get("res"))
        _, q = c.req("GET", f"/api/keys/{bkey}")
        check("核对期间交包后新包不丢,最终仍命中", q["hit"] is True, q)
        _, body = c.req("GET", f"/download/{bkey}", expect=200)
        check("大键最终下载到完好包",
              hashlib.sha256(body).hexdigest() == big_digest)
        check("核对+并发交包在合理时间内完成", time.monotonic() - t0 < 45)

        # ---- 场景 5b:锁内复检分支的确定性白盒覆盖 -------------------------
        sys.path.insert(0, os.path.join(ROOT, "app"))
        os.environ["DB_PATH"] = os.path.join(tmp, "whitebox.db")
        if "app" in sys.modules:
            del sys.modules["app"]
        import app as cacheapp  # noqa: E402

        wb = os.environ["DB_PATH"]
        wconn = sqlite3.connect(wb)
        wconn.execute(
            "INSERT INTO keys(cache_key, round, state, digest, updated_at)"
            " VALUES('wb-key', 1, 'available', ?, ?)", (big_digest, "2026-01-01T00:00:00+00:00"))
        wconn.execute(
            "INSERT INTO bundles(cache_key, round, worker_id, digest, size,"
            " data, verified, created_at) VALUES('wb-key', 1, 'worker-a',"
            " ?, ?, ?, 0, ?)",
            (big_digest, len(big), b"X" + big[1:], "2026-01-01T00:00:00+00:00"))
        wconn.commit()
        wconn.close()

        gate = threading.Event()
        orig_match = cacheapp.digest_matches
        calls = {"n": 0}

        def gated_match(stored, data):
            calls["n"] += 1
            if calls["n"] == 1:
                # Park inside the read-phase scan until the concurrent insert
                # has landed, then enter the write transaction.
                gate.wait(10)
            return orig_match(stored, data)

        cacheapp.digest_matches = gated_match
        wb_result = {}

        def verify_worker():
            wb_result["row"] = cacheapp.verify_available_key("wb-key")

        vth = threading.Thread(target=verify_worker)
        vth.start()
        deadline = time.monotonic() + 10
        while calls["n"] == 0 and time.monotonic() < deadline:
            time.sleep(0.02)
        # Same-round intact bundle arrives DURING verification.
        wconn = sqlite3.connect(wb)
        wconn.execute(
            "INSERT INTO bundles(cache_key, round, worker_id, digest, size,"
            " data, verified, created_at) VALUES('wb-key', 1, 'worker-b',"
            " ?, ?, ?, 1, ?)",
            (big_digest, len(big), big, "2026-01-01T00:00:01+00:00"))
        wconn.commit()
        wconn.close()
        gate.set()
        vth.join(timeout=15)
        cacheapp.digest_matches = orig_match
        check("锁内复检捞到核对期间入库的新包,未误隔离",
              wb_result["row"]["state"] == "available", dict(wb_result["row"]))

        # ---- 场景 6:核对某键时其他键照常领回执、交包 ----------------------
        # Reset every marker and keep one corrupt + one intact 128 MiB copy so
        # the next query performs a real, slow full scan.
        tamper(db_path, "UPDATE bundles SET verified=0 WHERE cache_key=?",
               (bkey,))
        corrupt_bundle(db_path, big_ids[0])
        other = "parallel-key"
        holder2 = {}
        th2 = threading.Thread(target=lambda: holder2.update(
            {"res": c.req("GET", f"/api/keys/{bkey}", timeout=60)}))
        th2.start()
        time.sleep(0.5)
        # these must not be blocked by the big-key verification
        _, rcp = c.req("POST", "/api/receipts",
                       {"cache_key": other, "worker_id": "worker-z"}, expect=200)
        check("核对期间其他键仍可领回执", rcp["receipt"] and rcp["round"] == 1, rcp)
        _, up = c.upload(rcp["receipt"], v2)
        check("核对期间其他键仍可交包并 available",
              up["state"] == "available", up)
        th2.join(timeout=60)
        check("被核对的键最终仍命中(好副本未被误伤)",
              holder2["res"][1]["hit"] is True, holder2.get("res"))
        _, body = c.req("GET", f"/download/{other}", expect=200)
        check("其他键下载内容正确", hashlib.sha256(body).hexdigest()
              == hashlib.sha256(v2).hexdigest())

        print(f"\n全部通过:{passed} 项损坏恢复检查")
    finally:
        if srv.proc is not None:
            srv.stop()


if __name__ == "__main__":
    main()
