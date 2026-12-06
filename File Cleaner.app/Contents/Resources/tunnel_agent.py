"""Tunnel agent for File Cleaner privacy hops.

Run on a computer, an Android phone with Termux, a local emulator, or a cloud VM.

Dial this Mac:
    python3 tunnel_agent.py --pair 123456 --host 192.168.1.20 --port 12345

Listen on a public virtual machine so the Mac dials you:
    python3 tunnel_agent.py --listen --port 8443 --pair 123456

The agent only forwards connections File Cleaner asks for. Quit it and the hop goes offline.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import socket
import ssl
import struct
import threading
from urllib.request import urlopen

TYPE_HELLO = 1
TYPE_WELCOME = 2
TYPE_PING = 3
TYPE_PONG = 4
TYPE_OPEN = 5
TYPE_OPEN_OK = 6
TYPE_OPEN_FAIL = 7
TYPE_DATA = 8
TYPE_CLOSE = 9
TYPE_ECHO = 10

TOKEN_PATH = Path.home() / ".file_cleaner_tunnel.json"


def _recvall(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("short read")
        buf.extend(chunk)
    return bytes(buf)


def _send_frame(sock: socket.socket, kind: int, payload: bytes = b"") -> None:
    sock.sendall(struct.pack("!BI", kind, len(payload)) + payload)


def _read_frame(sock: socket.socket) -> tuple[int, bytes]:
    kind, size = struct.unpack("!BI", _recvall(sock, 5))
    if size > 1024 * 1024:
        raise ConnectionError("frame too large")
    return kind, _recvall(sock, size) if size else b""


def _public_ip() -> str:
    try:
        with urlopen("https://api.ipify.org", timeout=8) as response:
            ip = response.read().decode().strip()
    except Exception:
        return ""
    return ip if len(ip) < 64 else ""


def _load_token() -> dict:
    try:
        data = json.loads(TOKEN_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_token(data: dict) -> None:
    tmp = TOKEN_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(TOKEN_PATH)


class Session:
    def __init__(self, sock: ssl.SSLSocket) -> None:
        self.sock = sock
        self._write_lock = threading.Lock()
        self._streams: dict[int, socket.socket] = {}

    def send(self, kind: int, payload: bytes = b"") -> None:
        with self._write_lock:
            _send_frame(self.sock, kind, payload)

    def serve(self) -> None:
        ip = _public_ip()
        while True:
            kind, payload = _read_frame(self.sock)
            if kind == TYPE_PING:
                self.send(TYPE_PONG, json.dumps({"ip": ip or _public_ip()}).encode())
            elif kind == TYPE_ECHO:
                self.send(TYPE_ECHO, payload)
            elif kind == TYPE_OPEN:
                self._open(payload)
            elif kind == TYPE_DATA and len(payload) >= 4:
                stream_id = struct.unpack("!I", payload[:4])[0]
                remote = self._streams.get(stream_id)
                if remote is not None:
                    try:
                        remote.sendall(payload[4:])
                    except OSError:
                        self._drop(stream_id)
            elif kind == TYPE_CLOSE and len(payload) >= 4:
                self._drop(struct.unpack("!I", payload[:4])[0])

    def _open(self, payload: bytes) -> None:
        try:
            body = json.loads(payload.decode() or "{}")
            stream_id = int(body["stream"])
            host = str(body["host"])
            port = int(body["port"])
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            return
        try:
            remote = socket.create_connection((host, port), timeout=20)
        except OSError as exc:
            self.send(TYPE_OPEN_FAIL, json.dumps({"stream": stream_id, "error": str(exc)}).encode())
            return
        self._streams[stream_id] = remote
        self.send(TYPE_OPEN_OK, json.dumps({"stream": stream_id}).encode())
        threading.Thread(target=self._pump, args=(stream_id, remote), daemon=True).start()

    def _pump(self, stream_id: int, remote: socket.socket) -> None:
        try:
            while True:
                data = remote.recv(65536)
                if not data:
                    break
                self.send(TYPE_DATA, struct.pack("!I", stream_id) + data)
        except OSError:
            pass
        self.send(TYPE_CLOSE, struct.pack("!I", stream_id))
        self._drop(stream_id)

    def _drop(self, stream_id: int) -> None:
        remote = self._streams.pop(stream_id, None)
        if remote is not None:
            try:
                remote.close()
            except OSError:
                pass


def _hello(args: argparse.Namespace) -> dict:
    saved = _load_token()
    token = ""
    if saved.get("host") == args.host and int(saved.get("port") or 0) == int(args.port):
        token = str(saved.get("token") or "")
    return {
        "op": "hello",
        "code": args.pair,
        "token": token,
        "name": args.name,
        "kind": args.kind,
    }


def _finish_welcome(args: argparse.Namespace, payload: bytes) -> None:
    body = json.loads(payload.decode() or "{}")
    if not body.get("ok"):
        raise SystemExit("Pairing was refused. Check the code shown on the Mac.")
    token = str(body.get("token") or "")
    if token:
        _save_token({"host": args.host, "port": args.port, "token": token, "name": args.name})
        print(f"Paired as {args.name}. Leave this running to stay in the chain.")


def dial(args: argparse.Namespace) -> None:
    raw = socket.create_connection((args.host, args.port), timeout=20)
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    sock = context.wrap_socket(raw, server_hostname=args.host)
    if args.pin:
        peer = sock.getpeercert(binary_form=True) or b""
        digest = hashlib.sha256(peer).hexdigest().upper()
        pretty = ":".join(digest[i:i + 2] for i in range(0, len(digest), 2))
        pin = args.pin.upper().replace("SHA256 FINGERPRINT=", "").strip()
        if pin and pin not in {pretty, digest}:
            raise SystemExit("The Mac certificate does not match --pin.")
    _send_frame(sock, TYPE_HELLO, json.dumps(_hello(args)).encode())
    kind, payload = _read_frame(sock)
    if kind != TYPE_WELCOME:
        raise SystemExit("The Mac did not accept the tunnel.")
    _finish_welcome(args, payload)
    sock.settimeout(None)
    Session(sock).serve()


def listen(args: argparse.Namespace) -> None:
    cert = Path(args.cert)
    key = Path(args.key)
    if not cert.is_file() or not key.is_file():
        import subprocess
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048",
                "-keyout", str(key), "-out", str(cert),
                "-days", "3650", "-nodes", "-subj", "/CN=FileCleanerTunnel",
            ],
            check=True,
        )
        os.chmod(key, 0o600)
    fingerprint = subprocess_fingerprint(cert)
    print(f"Listening on port {args.port}.")
    print(fingerprint)
    print("Enter that fingerprint on the Mac if it asks you to confirm this machine.")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("0.0.0.0", args.port))
    server.listen(8)
    while True:
        client, addr = server.accept()
        try:
            tls = context.wrap_socket(client, server_side=True)
            kind, payload = _read_frame(tls)
            if kind != TYPE_HELLO:
                tls.close()
                continue
            hello = json.loads(payload.decode() or "{}")
            saved = _load_token()
            token = str(hello.get("token") or "")
            code = str(hello.get("code") or "")
            expected = str(saved.get("token") or "")
            if expected and token == expected:
                reply_token = expected
                ok = True
            elif code and code == args.pair:
                reply_token = token or os.urandom(16).hex()
                ok = True
            else:
                reply_token = ""
                ok = False
            _send_frame(tls, TYPE_WELCOME, json.dumps({"ok": ok, "token": reply_token}).encode())
            if not ok:
                tls.close()
                continue
            _save_token({"host": args.host or addr[0], "port": args.port, "token": reply_token, "name": args.name})
            print(f"Mac connected from {addr[0]}.")
            tls.settimeout(None)
            Session(tls).serve()
        except Exception as exc:
            print(f"Connection closed: {exc}")
            try:
                client.close()
            except OSError:
                pass


def subprocess_fingerprint(cert: Path) -> str:
    import subprocess
    return subprocess.check_output(
        ["openssl", "x509", "-in", str(cert), "-noout", "-fingerprint", "-sha256"],
        text=True,
    ).strip()


def main() -> None:
    parser = argparse.ArgumentParser(description="File Cleaner tunnel hop")
    parser.add_argument("--pair", default="", help="One-time code from the Mac")
    parser.add_argument("--host", default="", help="Mac address to dial, or a label when listening")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--name", default=socket.gethostname() or "Device")
    parser.add_argument("--kind", default="computer", choices=("phone", "computer", "emulator", "cloud"))
    parser.add_argument("--pin", default="", help="SHA-256 fingerprint of the Mac certificate")
    parser.add_argument("--listen", action="store_true", help="Wait for the Mac to connect")
    parser.add_argument("--cert", default="tunnel.pem")
    parser.add_argument("--key", default="tunnel.key")
    args = parser.parse_args()
    if args.listen:
        if not args.pair:
            raise SystemExit("Pass --pair with the code from the Mac.")
        if not args.port:
            args.port = 8443
        listen(args)
        return
    if not args.host or not args.port:
        raise SystemExit("Pass --host and --port from the privacy panel, plus --pair.")
    dial(args)


if __name__ == "__main__":
    main()
