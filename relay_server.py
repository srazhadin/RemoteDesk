"""RemoteDesk relay server.

Lets two RemoteDesk clients behind NAT find each other by ID. The relay only forwards
encrypted bytes; it cannot see the screen/keyboard data (end-to-end encryption).

Usage:  RemoteDeskRelay.exe [--port 7071] [--host 0.0.0.0]
"""
import argparse
import hashlib
import json
import os
import secrets
import socket
import struct
import sys
import threading
import time

DATA_DIR = os.environ.get("RELAY_DATA_DIR") or (
    "/data" if os.path.isdir("/data") else os.path.dirname(os.path.abspath(sys.argv[0]))
)
ID_DB = os.path.join(DATA_DIR, "relay_ids.json")
PAIR_TIMEOUT = 20


def log(*a):
    print(time.strftime("[%Y-%m-%d %H:%M:%S]"), *a, flush=True)


def recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("closed")
        buf += chunk
    return buf


def recv_msg(sock):
    (n,) = struct.unpack(">I", recv_exact(sock, 4))
    if n > 65536:
        raise ConnectionError("too big")
    return json.loads(recv_exact(sock, n).decode())


def send_msg(sock, obj):
    data = json.dumps(obj).encode()
    sock.sendall(struct.pack(">I", len(data)) + data)


class Relay:
    def __init__(self):
        self.lock = threading.Lock()
        self.hosts = {}       # id -> control socket
        self.pending = {}     # token -> (viewer socket, event, holder)
        self.owners = self._load()

    def _load(self):
        try:
            with open(ID_DB, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save(self):
        try:
            with open(ID_DB, "w", encoding="utf-8") as f:
                json.dump(self.owners, f)
        except OSError:
            pass

    def handle(self, sock, addr):
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            sock.settimeout(15)
            msg = recv_msg(sock)
            t = msg.get("t")
            if t == "register":
                self._register(sock, addr, msg)
            elif t == "connect":
                self._connect(sock, addr, msg)
            elif t == "accept":
                self._accept(sock, msg)
                return  # socket ownership moved to the pipe
            elif t in ("ping", "health", "check"):
                with self.lock:
                    count = len(self.hosts)
                send_msg(sock, {"t": "pong", "status": "ok", "online_hosts": count, "version": "1.0"})
                sock.close()
            else:
                sock.close()
        except Exception:
            try:
                sock.close()
            except OSError:
                pass

    def _register(self, sock, addr, msg):
        cid = str(msg.get("id", ""))
        secret_hash = hashlib.sha256(str(msg.get("secret", "")).encode()).hexdigest()
        if not cid.isdigit():
            sock.close()
            return
        with self.lock:
            owner = self.owners.get(cid)
            if owner and owner != secret_hash:
                send_msg(sock, {"t": "id_taken"})
                sock.close()
                return
            if not owner:
                self.owners[cid] = secret_hash
                self._save()
            old = self.hosts.get(cid)
            self.hosts[cid] = sock
        if old:
            try:
                old.close()
            except OSError:
                pass
        send_msg(sock, {"t": "registered"})
        log(f"host online  id={cid} from {addr[0]}")
        sock.settimeout(None)
        try:
            # keep-alive loop on the control connection
            while True:
                time.sleep(30)
                with self.lock:
                    if self.hosts.get(cid) is not sock:
                        break
                    send_msg(sock, {"t": "ping"})
        except Exception:
            pass
        finally:
            with self.lock:
                if self.hosts.get(cid) is sock:
                    del self.hosts[cid]
            try:
                sock.close()
            except OSError:
                pass
            log(f"host offline id={cid}")

    def _connect(self, sock, addr, msg):
        target = str(msg.get("id", "")).replace(" ", "")
        with self.lock:
            host = self.hosts.get(target)
        if not host:
            send_msg(sock, {"t": "error", "msg": "Удалённый компьютер не в сети (не подключён к relay-серверу)"})
            sock.close()
            return
        token = secrets.token_hex(16)
        ev = threading.Event()
        holder = {}
        with self.lock:
            self.pending[token] = (sock, ev, holder)
            try:
                send_msg(host, {"t": "incoming", "token": token})
            except OSError:
                pass
        if not ev.wait(PAIR_TIMEOUT):
            with self.lock:
                self.pending.pop(token, None)
            try:
                send_msg(sock, {"t": "error", "msg": "Удалённый компьютер не ответил"})
            except OSError:
                pass
            sock.close()
            return
        log(f"session {addr[0]} -> id={target}")

    def _accept(self, sock, msg):
        with self.lock:
            entry = self.pending.pop(str(msg.get("token", "")), None)
        if not entry:
            sock.close()
            return
        viewer, ev, _ = entry
        try:
            send_msg(viewer, {"t": "paired"})
            send_msg(sock, {"t": "paired"})
        except OSError:
            viewer.close()
            sock.close()
            ev.set()
            return
        viewer.settimeout(None)
        sock.settimeout(None)
        try:
            for s in (viewer, sock):
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1024 * 1024)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
        except OSError:
            pass
        ev.set()
        threading.Thread(target=pipe, args=(viewer, sock), daemon=True).start()
        threading.Thread(target=pipe, args=(sock, viewer), daemon=True).start()


def pipe(src, dst):
    try:
        while True:
            data = src.recv(262144)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        for s in (src, dst):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass


def main():
    ap = argparse.ArgumentParser(description="RemoteDesk relay server")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=7071)
    args = ap.parse_args()
    relay = Relay()
    ls = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    ls.bind((args.host, args.port))
    ls.listen(128)
    log(f"RemoteDesk relay listening on {args.host}:{args.port}")
    try:
        while True:
            conn, addr = ls.accept()
            threading.Thread(target=relay.handle, args=(conn, addr), daemon=True).start()
    except KeyboardInterrupt:
        log("stopped")


if __name__ == "__main__":
    main()
