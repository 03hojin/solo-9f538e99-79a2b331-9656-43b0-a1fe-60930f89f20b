#!/usr/bin/env python3
"""端到端自测:冲突隔离 + 维护者复验 + 恢复下载。

直接运行: python3 scripts/selftest.py
脚本会用临时 SQLite 库在随机端口拉起 app,跑完后自动清理。
"""
import hashlib
import io
import json
import os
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
        z.writestr("assets/style.css", f"body {{ color: {'#111' if marker == 'v1' else '#222'}; }}")
    return buf.getvalue()


class Client:
    def __init__(self, base):
        self.base = base

    def req(self, method, path, body=None, headers=None, expect=None):
        url = self.base + path
        data = None
        hdrs = dict(headers or {})
        if isinstance(body, (dict, list)):
            data = json.dumps(body).encode()
            hdrs["Content-Type"] = "application/json"
        elif isinstance(body, bytes):
            data = body
        r = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(r) as resp:
                status, raw = resp.status, resp.read()
                ctype = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read()
            ctype = e.headers.get("Content-Type", "")
        if expect is not None:
            check(f"{method} {path} -> {expect}", status == expect, f"got {status}: {raw[:200]}")
        if "application/json" in ctype:
            return status, json.loads(raw)
        return status, raw

    def upload(self, receipt, blob, expect=200):
        boundary = "----selftestboundary"
        parts = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"receipt\"\r\n\r\n{receipt}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"bundle\"; filename=\"b.zip\"\r\n"
            f"Content-Type: application/zip\r\n\r\n"
        ).encode() + blob + f"\r\n--{boundary}--\r\n".encode()
        return self.req("POST", "/api/upload", body=parts,
                        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                        expect=expect)


def main():
    tmp = tempfile.mkdtemp(prefix="cache-selftest-")
    port = 18731
    env = dict(os.environ, DB_PATH=os.path.join(tmp, "cache.db"),
               PORT=str(port), MAINTAINER_TOKEN=TOKEN)
    proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "app", "app.py")],
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    c = Client(base)
    try:
        for _ in range(100):
            try:
                c.req("GET", "/api/keys")
                break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("server did not start")

        v1, v2 = make_zip("v1"), make_zip("v2")
        d1, d2 = hashlib.sha256(v1).hexdigest(), hashlib.sha256(v2).hexdigest()
        key = "frontend-main"

        # ---- 新键:查询未命中 -> 首包可下载 --------------------------------
        _, q = c.req("GET", f"/api/keys/{key}")
        check("新键查询未命中 no_artifact", q["hit"] is False and q["miss_reason"] == "no_artifact", q)

        _, ra = c.req("POST", "/api/receipts", {"cache_key": key, "worker_id": "worker-a"}, expect=200)
        _, rb = c.req("POST", "/api/receipts", {"cache_key": key, "worker_id": "worker-b"}, expect=200)
        check("回执绑定第 1 轮", ra["round"] == 1 and rb["round"] == 1, (ra, rb))

        _, up = c.upload(ra["receipt"], v1)
        check("首包上传后 available", up["state"] == "available" and up["sha256"] == d1, up)

        _, body = c.req("GET", f"/download/{key}", expect=200)
        check("首包即可下载且内容一致", hashlib.sha256(body).hexdigest() == d1)

        # ---- 同轮不同摘要 -> 隔离 ----------------------------------------
        _, up2 = c.upload(rb["receipt"], v2)
        check("同轮不同摘要触发隔离", up2["state"] == "quarantined", up2)

        _, q = c.req("GET", f"/api/keys/{key}")
        check("隔离后查询未命中 quarantined", q["miss_reason"] == "quarantined" and q["hit"] is False, q)
        c.req("GET", f"/download/{key}", expect=409)
        check("隔离后下载被阻断", True)

        # ---- 维护者复验 ---------------------------------------------------
        c.req("POST", f"/api/keys/{key}/reverify", {"token": "wrong"}, expect=403)
        check("错误令牌不能开复验", True)
        # 旧回执失效(领一个未使用的第 1 轮回执,复验后再交)
        _, r_old = c.req("POST", "/api/receipts", {"cache_key": key, "worker_id": "worker-a"})
        _, rv = c.req("POST", f"/api/keys/{key}/reverify", {"token": TOKEN}, expect=200)
        check("复验开启新一轮", rv["state"] == "reverifying" and rv["round"] == 2, rv)
        _, stale = c.upload(r_old["receipt"], v1, expect=409)
        check("旧回执交包无效", "stale" in stale["error"], stale)

        # 复验期间:立即未命中 / 限时等待
        t0 = time.monotonic()
        _, q = c.req("GET", f"/api/keys/{key}")
        check("复验期间立即返回未命中", q["miss_reason"] == "reverifying" and time.monotonic() - t0 < 1, q)
        t0 = time.monotonic()
        _, q = c.req("GET", f"/api/keys/{key}?wait=2")
        dt = time.monotonic() - t0
        check("限时等待约 2s 后仍未命中", q["miss_reason"] == "reverifying" and 1.8 <= dt <= 4, f"{dt:.2f}s {q}")

        # ---- 复验:需两台不同工作器相同摘要 -------------------------------
        _, ra2 = c.req("POST", "/api/receipts", {"cache_key": key, "worker_id": "worker-a"})
        _, ra3 = c.req("POST", "/api/receipts", {"cache_key": key, "worker_id": "worker-a"})
        _, rb2 = c.req("POST", "/api/receipts", {"cache_key": key, "worker_id": "worker-b"})
        check("新回执绑定第 2 轮", ra2["round"] == 2 and rb2["round"] == 2, (ra2, rb2))

        _, up = c.upload(ra2["receipt"], v1)
        check("复验首包不恢复(需两台)", up["state"] == "reverifying", up)
        _, up = c.upload(ra3["receipt"], v1)
        check("同一工作器重复摘要不计数", up["state"] == "reverifying", up)

        # 等待中的查询应在恢复后立刻返回命中
        holder = {}
        def waiter():
            holder["res"] = c.req("GET", f"/api/keys/{key}?wait=10")
            holder["dt"] = time.monotonic() - t0
        t0 = time.monotonic()
        th = threading.Thread(target=waiter)
        th.start()
        time.sleep(0.5)
        _, up = c.upload(rb2["receipt"], v1)
        check("第二台工作器相同摘要 -> 恢复", up["state"] == "available" and up["sha256"] == d1, up)
        th.join(timeout=10)
        check("限时等待的查询被及时唤醒且命中",
              holder["res"][1]["hit"] is True and holder["dt"] < 5, holder.get("res"))

        _, body = c.req("GET", f"/download/{key}", expect=200)
        check("恢复后下载内容一致", hashlib.sha256(body).hexdigest() == d1)

        # ---- 恢复后同轮再现不同摘要 -> 再次隔离,可再走一轮复验 -----------
        _, rc = c.req("POST", "/api/receipts", {"cache_key": key, "worker_id": "worker-c"})
        _, up = c.upload(rc["receipt"], v2)
        check("恢复后再遇不同摘要再次隔离", up["state"] == "quarantined", up)
        _, rv = c.req("POST", f"/api/keys/{key}/reverify", {"token": TOKEN}, expect=200)
        check("可开启第二轮复验", rv["round"] == 3, rv)
        _, rx = c.req("POST", "/api/receipts", {"cache_key": key, "worker_id": "worker-x"})
        _, ry = c.req("POST", "/api/receipts", {"cache_key": key, "worker_id": "worker-y"})
        c.upload(rx["receipt"], v2)
        _, up = c.upload(ry["receipt"], v2)
        check("第二轮复验以 v2 恢复", up["state"] == "available" and up["sha256"] == d2, up)
        _, body = c.req("GET", f"/download/{key}", expect=200)
        check("恢复后下载到 v2", hashlib.sha256(body).hexdigest() == d2)

        # ---- 其它约束 ------------------------------------------------------
        _, rz = c.req("POST", "/api/receipts", {"cache_key": key, "worker_id": "worker-z"})
        c.upload(rz["receipt"], v2)
        _, dup = c.upload(rz["receipt"], v2, expect=409)
        check("回执一次性,重复使用被拒", "already used" in dup["error"], dup)
        _, miss = c.req("GET", "/api/keys/never-seen")
        check("未知键未命中 no_artifact", miss["miss_reason"] == "no_artifact", miss)

        print(f"\n全部通过:{passed} 项检查")
    finally:
        proc.terminate()
        proc.wait(timeout=5)


if __name__ == "__main__":
    main()
