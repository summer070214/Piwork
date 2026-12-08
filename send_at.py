import argparse
import base64
from datetime import datetime, timezone
from getpass import getpass
from glob import glob
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.parse import urlsplit

CHUNK = 512
DEFAULT_URL = "http://132op030099cv.vicp.fun:18407/upload"
DEFAULT_TEXT = "你好，我是树莓派"
DEFAULT_IMAGE = Path("photo.jpg")
IMAGE_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}
WATCH_INTERVAL = 1
STABLE_SECONDS = 3


def notice(message):
    print(message, file=sys.stderr, flush=True)


def find_port(serial, baud, verbose):
    candidates = sorted(glob("/dev/ttyUSB*"))
    if not candidates:
        raise OSError("未找到 /dev/ttyUSB*。请检查 USB 连接，或用 --port 指定已知 AT 串口")
    for candidate in candidates:
        notice(f"正在探测 AT 串口 {candidate}")
        try:
            with serial.Serial(candidate, baud, timeout=0.2, write_timeout=5,
                               exclusive=True) as uart:
                uart.reset_input_buffer()
                Modem(uart, verbose).command("AT", 2)
            notice(f"已找到 AT 串口 {candidate}")
            return candidate
        except (OSError, RuntimeError) as exc:
            notice(f"{candidate} 探测失败：{exc}")
    raise OSError("没有可用 AT 串口，请检查设备权限、波特率及串口是否被占用")


class Modem:
    def __init__(self, serial_port, verbose):
        self.port = serial_port
        self.verbose = verbose
        self.buffer = bytearray()
        self.in_data_mode = False

    def read_more(self, deadline):
        if time.monotonic() >= deadline:
            raise TimeoutError("等待模块响应超时")
        self.buffer.extend(self.port.read(min(self.port.in_waiting or 1, 4096)))

    def line(self, deadline, prompt=False):
        while True:
            if prompt and self.buffer.lstrip(b"\r\n ").startswith(b">"):
                end = self.buffer.index(b">") + 1
                del self.buffer[:end]
                return b">"
            end = self.buffer.find(b"\n")
            if end >= 0:
                line = bytes(self.buffer[:end]).strip()
                del self.buffer[:end + 1]
                if line:
                    if self.verbose:
                        print(line.decode("ascii", errors="replace"), file=sys.stderr)
                    return line
            else:
                self.read_more(deadline)

    def write(self, data):
        if self.port.write(data) != len(data):
            raise OSError("串口写入不完整")

    def start(self, command):
        if self.verbose:
            print(command, file=sys.stderr)
        self.write(command.encode("ascii") + b"\r\n")

    def expect(self, deadline, *expected):
        while True:
            line = self.line(deadline, prompt=b">" in expected)
            if line in expected:
                return line
            if line in (b"ERROR", b"SEND FAIL") or line.startswith(b"+CME ERROR:"):
                raise RuntimeError(line.decode("ascii", errors="replace"))

    def command(self, command, timeout=5):
        self.start(command)
        self.expect(time.monotonic() + timeout, b"OK")

    def configure_pdp(self, apn):
        self.start(f'AT+QICSGP=1,1,"{apn}","","",0')
        time.sleep(10)
        self.expect(time.monotonic() + 1, b"OK")

    def activate(self):
        for attempt in range(1, 4):
            notice(f"第 {attempt}/3 次激活 PDP 1")
            self.start("AT+QIACT=1")
            time.sleep(5)
            try:
                self.expect(time.monotonic() + 1, b"OK")
            except (RuntimeError, TimeoutError):
                notice("PDP 激活失败，执行 AT+QIDEACT=1")
                self.deactivate(3)
            else:
                self.start("AT+QIACT?")
                time.sleep(1)
                self.expect(time.monotonic() + 1, b"OK")
                return
        raise RuntimeError("PDP 连续 3 次激活失败")

    def deactivate(self, delay):
        self.start("AT+QIDEACT=1")
        time.sleep(delay)
        try:
            self.expect(time.monotonic() + 1, b"OK")
        except (RuntimeError, TimeoutError) as exc:
            notice(f"PDP 去激活未确认：{exc}")

    def prepare_connection(self, host, port, apn):
        for attempt in range(1, 4):
            notice(f"第 {attempt}/3 轮配网")
            try:
                self.configure_pdp(apn)
                self.activate()
            except (RuntimeError, TimeoutError) as exc:
                notice(f"本轮配网失败：{exc}")
                if attempt == 3:
                    raise
                continue
            try:
                notice(f"正在连接 {host}:{port}，最多等待 150 秒")
                self.connect(host, port)
                return
            except (RuntimeError, TimeoutError) as exc:
                notice(f"TCP 建连失败：{exc}")
                self.start("AT+QICLOSE=0")
                time.sleep(2)
                try:
                    self.expect(time.monotonic() + 1, b"OK")
                except (RuntimeError, TimeoutError) as close_error:
                    notice(f"关闭 TCP 未确认：{close_error}")
                self.deactivate(2)
                if attempt == 3:
                    raise

    def close_socket(self):
        try:
            self.command("AT+QICLOSE=0", 10)
        except (OSError, RuntimeError) as exc:
            notice(f"关闭 TCP 时模块返回：{exc}")

    def connect(self, host, port):
        self.start(f'AT+QIOPEN=1,0,"TCP","{host}",{port},0,0')
        deadline = time.monotonic() + 150
        accepted = opened = False
        while not (accepted and opened):
            line = self.line(deadline)
            if line == b"OK":
                accepted = True
            if line == b"ERROR" or line.startswith(b"+CME ERROR:"):
                raise RuntimeError(line.decode("ascii", errors="replace"))
            result = re.fullmatch(rb"\+QIOPEN:\s*0,\s*(\d+)", line)
            if result:
                if result[1] != b"0":
                    raise RuntimeError(f"连接失败，QIOPEN 错误码 {result[1].decode()}")
                opened = True

    def send(self, data, progress=False):
        next_update = 64 * 1024
        for offset in range(0, len(data), CHUNK):
            block = data[offset:offset + CHUNK]
            self.start(f"AT+QISEND=0,{len(block)}")
            try:
                self.expect(time.monotonic() + 10, b">")
            except TimeoutError:
                self.in_data_mode = True
                raise
            self.in_data_mode = True
            self.write(block)
            self.expect(time.monotonic() + 60, b"SEND OK")
            self.in_data_mode = False
            sent = offset + len(block)
            if progress and (sent >= next_update or sent == len(data)):
                notice(f"模组确认发送 {sent:,}/{len(data):,} 字节")
                next_update = sent + 64 * 1024

    def receive(self, deadline):
        self.start("AT+QIRD=0,1500")
        while True:
            line = self.line(deadline)
            match = re.fullmatch(rb"\+QIRD:\s*(\d+)", line)
            if match:
                size = int(match[1])
                if size > 1500:
                    raise RuntimeError(f"模块返回异常读取长度 {size}")
                while len(self.buffer) < size:
                    self.read_more(deadline)
                data = bytes(self.buffer[:size])
                del self.buffer[:size]
                self.expect(deadline, b"OK")
                return data
            if line == b"ERROR" or line.startswith(b"+CME ERROR:"):
                raise RuntimeError(line.decode("ascii", errors="replace"))


def read_feedback(modem):
    deadline = time.monotonic() + 60
    data = bytearray()
    while time.monotonic() < deadline:
        block = modem.receive(min(deadline, time.monotonic() + 5))
        data.extend(block)
        if len(data) > 32768:
            raise RuntimeError("HTTP 回执超过 32 KiB")
        head, boundary, body = data.partition(b"\r\n\r\n")
        if boundary:
            lines = head.split(b"\r\n")
            status = re.match(rb"HTTP/1\.[01] ([0-9]{3})(?: |$)", lines[0])
            lengths = [line.split(b":", 1)[1].strip() for line in lines[1:]
                       if line.lower().startswith(b"content-length:")]
            if (not status or len(lengths) != 1 or not lengths[0].isdigit()
                    or any(line.lower().startswith(b"transfer-encoding:") for line in lines[1:])):
                raise RuntimeError("需要带 Content-Length 的 HTTP/1.x 回执")
            size = int(lengths[0])
            if len(head) + 4 + size > 32768:
                raise RuntimeError("HTTP 回执超过 32 KiB")
            if len(body) >= size:
                body = body[:size].decode("utf-8", errors="replace")
                try:
                    body = json.loads(body)
                except ValueError:
                    pass
                return {"http_status": int(status[1]), "response": body}
        if not block:
            time.sleep(0.2)
    raise TimeoutError("等待网站完整回执超时")


def main():
    parser = argparse.ArgumentParser(description="经移远模组 AT 串口上传并保存网站回执")
    parser.add_argument("--port", help="默认扫描 /dev/ttyUSB*，也可指定已知 AT 串口")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--url", default=DEFAULT_URL, help=f"默认 {DEFAULT_URL}")
    parser.add_argument("--apn", default="UNINET")
    parser.add_argument("--feedback", type=Path, help="单项默认 feedback.json，两项默认分别保存")
    parser.add_argument("--verbose", action="store_true")
    payload = parser.add_mutually_exclusive_group()
    payload.add_argument("--text")
    payload.add_argument("--image", type=Path)
    payload.add_argument("--watch", type=Path, metavar="DIR",
                         help="持续上传目录内新出现或被替换的 JPG、PNG")
    args = parser.parse_args()

    url = urlsplit(args.url)
    host = url.hostname or ""
    target = url.path or "/"
    if url.query:
        target += "?" + url.query
    if (url.scheme != "http" or url.username is not None or url.fragment
            or not re.fullmatch(r"[A-Za-z0-9.-]+", host)
            or not re.fullmatch(r"[\x21-\x7e]+", target)):
        parser.error("请使用 http://域名或IPv4:端口/路径，路径中的中文请先做 URL 编码")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", args.apn):
        parser.error("APN 包含无效字符")
    if args.watch is not None:
        if not args.watch.is_dir():
            parser.error("--watch 必须是现有目录")
        if args.feedback is not None:
            parser.error("监控模式会在 monitored-feedback 中为每次上传生成独立回执")
        uploads = []
    elif args.text is None and args.image is None:
        if args.feedback is not None:
            parser.error("指定 --feedback 时请同时指定 --text 或 --image")
        uploads = [
            (DEFAULT_TEXT, None, Path("text-feedback.json")),
            (None, DEFAULT_IMAGE, Path("image-feedback.json")),
        ]
    else:
        uploads = [(args.text, args.image, args.feedback or Path("feedback.json"))]

    import serial

    notice(f"上传地址 {args.url}，APN {args.apn}，波特率 {args.baud}")
    if len(uploads) == 2:
        notice(f"默认先发送文字「{DEFAULT_TEXT}」，再发送当前目录的 {DEFAULT_IMAGE}")
    password = os.environ.get("UPLOAD_PASSWORD")
    if not password:
        try:
            password = getpass("请输入网站接收端密码（用户 pi，输入隐藏）：")
        except EOFError:
            parser.error("当前终端无法读取密码，请在交互终端运行")
        if not password:
            parser.error("接收端密码不能为空")

    uart = args.port or find_port(serial, args.baud, args.verbose)
    credentials = base64.b64encode(("pi:" + password).encode("utf-8")).decode("ascii")
    if args.watch is not None:
        def send_image(image, feedback_path):
            return upload(serial, uart, args, host, url.port or 80, target,
                          credentials, None, image, feedback_path)

        watch_folder(args.watch, send_image)
        return 0

    success = True
    for message, image, feedback_path in uploads:
        success &= upload(serial, uart, args, host, url.port or 80, target,
                          credentials, message, image, feedback_path)
    return 0 if success else 1


def scan_images(directory):
    images = {}
    for path in sorted(directory.iterdir()):
        if path.suffix.lower() not in IMAGE_TYPES or path.is_symlink():
            continue
        try:
            stat = path.stat()
            if path.is_file():
                images[path] = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
        except FileNotFoundError:
            continue
    return images


def watch_folder(directory, send_image):
    feedback_dir = directory / "monitored-feedback"
    feedback_dir.mkdir(exist_ok=True)
    handled = scan_images(directory)
    pending = {}
    notice(f"正在监控 {directory.resolve()}，启动时已有 {len(handled)} 张图片")
    notice(f"新图片稳定 {STABLE_SECONDS} 秒后上传。按 Ctrl+C 停止")
    while True:
        time.sleep(WATCH_INTERVAL)
        current = scan_images(directory)
        handled = {path: signature for path, signature in handled.items() if path in current}
        pending = {path: entry for path, entry in pending.items() if path in current}
        now = time.monotonic()
        for path, signature in current.items():
            if handled.get(path) == signature:
                pending.pop(path, None)
                continue
            previous, since = pending.get(path, (None, now))
            if previous != signature:
                pending[path] = (signature, now)
                continue
            if now - since < STABLE_SECONDS or signature[1] == 0:
                continue
            try:
                latest = path.stat()
            except FileNotFoundError:
                continue
            if (latest.st_ino, latest.st_size, latest.st_mtime_ns) != signature:
                continue
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            feedback_path = feedback_dir / f"{stamp}-{path.name[:80]}.json"
            notice(f"发现新图片 {path.name}，开始发送")
            if not send_image(path, feedback_path):
                notice("本次上传未确认成功，请查看回执。监控将继续等待新图片")
            handled[path] = signature
            del pending[path]


def upload(serial, uart, args, host, port, target, credentials, message, image, feedback_path):
    label = f"图片 {image}" if image else "文字"
    feedback = {"ok": False, "url": args.url,
                "timestamp": datetime.now(timezone.utc).isoformat()}
    stage = f"读取{label}"
    try:
        body, content_type = load_payload(message, image)
        feedback["payload_bytes"] = len(body)
        notice(f"开始上传{label}，共 {len(body):,} 字节")
        stage = f"打开 AT 串口 {uart}"
        notice(stage)
        with serial.Serial(uart, args.baud, timeout=0.2, write_timeout=5,
                           exclusive=True) as serial_port:
            serial_port.reset_input_buffer()
            modem = Modem(serial_port, args.verbose)
            stage = "检查模组 AT 响应"
            modem.command("AT")
            modem.command("ATE0")
            stage = "激活 PDP 和建立 TCP"
            modem.prepare_connection(host, port, args.apn)
            try:
                stage = "发送 HTTP 请求"
                notice("TCP 已连接，开始用 AT+QISEND 发送")
                headers = (
                    f"POST {target} HTTP/1.1\r\nHost: {host}:{port}\r\n"
                    f"Authorization: Basic {credentials}\r\nContent-Type: {content_type}\r\n"
                    f"Content-Length: {len(body)}\r\nAccept: application/json\r\n"
                    "Connection: keep-alive\r\n\r\n"
                ).encode("ascii")
                modem.send(headers)
                modem.send(body, progress=True)
                stage = "读取网站回执"
                notice("正在用 AT+QIRD 读取网站回执，最多等待 60 秒")
                feedback.update(read_feedback(modem))
                response = feedback["response"]
                feedback["ok"] = (200 <= feedback["http_status"] < 300
                                  and isinstance(response, dict)
                                  and response.get("ok") is True)
                if feedback["ok"]:
                    notice(f"网站已确认保存，HTTP {feedback['http_status']}")
                else:
                    feedback["error"] = f"网站未确认保存，HTTP {feedback['http_status']}"
                    if feedback["http_status"] == 401:
                        feedback["error"] += "，请检查接收端密码"
                    elif feedback["http_status"] == 404:
                        feedback["error"] += "，请检查公网转发和 /upload 路径"
            finally:
                if not modem.in_data_mode:
                    modem.close_socket()
                else:
                    notice("模组可能仍在等待数据。再次上传前，请确认串口已恢复 AT 命令状态")
    except (OSError, RuntimeError, ValueError) as exc:
        feedback["error"] = f"{stage}失败：{exc}"

    if not feedback["ok"]:
        notice(feedback["error"])
    report = json.dumps(feedback, ensure_ascii=False, indent=2)
    feedback_path.write_text(report + "\n", encoding="utf-8")
    notice(f"回执已写入 {feedback_path.resolve()}")
    print(report)
    return feedback["ok"]


def load_payload(message, image):
    if image:
        content_type = IMAGE_TYPES.get(image.suffix.lower())
        if content_type is None:
            raise ValueError("图片请使用 JPG 或 PNG")
        if image.stat().st_size > 2 * 1024 * 1024:
            raise ValueError("示例站点限制图片为 2 MiB")
        body = image.read_bytes()
    else:
        content_type = "text/plain; charset=utf-8"
        body = message.encode("utf-8")
        if len(body) > 8192:
            raise ValueError("文字超过 8192 字节")
    if not body:
        raise ValueError("上传内容为空")
    return body, content_type


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        notice("已停止")
        sys.exit(130)
    except (OSError, ValueError, ImportError) as exc:
        sys.exit(f"运行失败：{exc}")
