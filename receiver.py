import argparse
import base64
from contextlib import closing
from datetime import datetime, timezone
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlsplit
from uuid import uuid4


class Receiver(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        self.request.settimeout(90)
        super().setup()

    def reply(self, status, body, content_type, challenge=False):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        if challenge:
            self.send_header("WWW-Authenticate", 'Basic realm="Pi upload", charset="UTF-8"')
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status, data, challenge=False):
        self.reply(status, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8", challenge)

    def reject(self, status, error, challenge=False):
        self.close_connection = True
        self.send_json(status, {"ok": False, "error": error}, challenge)

    def authenticate(self):
        provided = self.headers.get("Authorization", "").encode("utf-8")
        if hmac.compare_digest(provided, self.server.authorization):
            return True
        self.reject(401, "凭据错误", challenge=True)
        return False

    def do_POST(self):
        if not self.authenticate():
            return
        if urlsplit(self.path).path != "/upload":
            self.reject(404, "上传路径为 /upload")
            return
        media = self.headers.get_content_type()
        signatures = {"image/jpeg": b"\xff\xd8\xff", "image/png": b"\x89PNG\r\n\x1a\n"}
        if media != "text/plain" and media not in signatures:
            self.reject(415, "仅支持 UTF-8 纯文本、JPEG 和 PNG")
            return
        length = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") or len(length) != 1 or not re.fullmatch(r"[0-9]{1,9}", length[0]):
            self.reject(411, "需要 Content-Length")
            return
        size = int(length[0])
        limit = 8192 if media == "text/plain" else 2 * 1024 * 1024
        if not 1 <= size <= limit:
            self.reject(413, f"有效长度为 1 至 {limit} 字节")
            return
        try:
            body = self.rfile.read(size)
        except TimeoutError:
            self.reject(408, "读取上传内容超时")
            return
        if len(body) != size:
            self.reject(400, "上传内容未收完整")
            return
        if media == "text/plain":
            try:
                body.decode("utf-8")
            except UnicodeDecodeError:
                self.reject(400, "文字须为 UTF-8")
                return
        elif not body.startswith(signatures[media]):
            self.reject(400, "图片文件头与 Content-Type 不符")
            return

        key = uuid4().hex
        created = datetime.now(timezone.utc).isoformat()
        try:
            with closing(sqlite3.connect(self.server.db_path)) as db, db:
                db.execute("INSERT INTO uploads VALUES (?, ?, ?, ?)", (key, created, media, body))
        except sqlite3.Error as exc:
            self.log_error("SQLite: %s", exc)
            self.reject(500, "服务器保存失败")
            return
        self.send_json(201, {"ok": True, "id": key, "bytes": size, "content_type": media,
                             "created_at": created, "view_path": f"/items/{key}"})

    def do_GET(self):
        if not self.authenticate():
            return
        path = urlsplit(self.path).path
        with closing(sqlite3.connect(self.server.db_path)) as db:
            if path == "/":
                rows = db.execute(
                    "SELECT id, created, media, length(body) FROM uploads ORDER BY rowid DESC LIMIT 50"
                ).fetchall()
                self.send_json(200, {"items": [
                    {"id": key, "created_at": created, "content_type": media,
                     "bytes": size, "view_path": f"/items/{key}"}
                    for key, created, media, size in rows
                ]})
                return
            match = re.fullmatch(r"/items/([a-f0-9]{32})", path)
            row = (db.execute("SELECT media, body FROM uploads WHERE id = ?", (match[1],)).fetchone()
                   if match else None)
        if row is None:
            self.reject(404, "记录不存在")
            return
        media, body = row
        self.reply(200, body, "text/plain; charset=utf-8" if media == "text/plain" else media)


def main():
    parser = argparse.ArgumentParser(description="文字和图片 HTTP 接收端")
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--db", type=Path, default=Path("uploads.sqlite3"))
    args = parser.parse_args()
    password = os.environ.get("UPLOAD_PASSWORD")
    if not password:
        parser.error("请设置环境变量 UPLOAD_PASSWORD")
    with closing(sqlite3.connect(args.db)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS uploads "
                   "(id TEXT PRIMARY KEY, created TEXT NOT NULL, media TEXT NOT NULL, body BLOB NOT NULL)")
    with ThreadingHTTPServer((args.bind, args.port), Receiver) as server:
        server.db_path = args.db
        server.authorization = b"Basic " + base64.b64encode(("pi:" + password).encode("utf-8"))
        print(f"监听 http://{args.bind}:{args.port}，数据库 {args.db}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
