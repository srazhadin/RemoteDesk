"""Networking: framing, end-to-end encryption (X25519 + AES-256-GCM), relay & LAN discovery."""
import hashlib
import ipaddress
import json
import socket
import struct
import threading
import time

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

PROTO_MAGIC = b"RDSK\x01"
DIRECT_PORT = 7070
RELAY_PORT = 7071
DISCOVERY_PORT = 7072
MAX_FRAME = 64 * 1024 * 1024


class ConnectionClosed(Exception):
    pass


class ProtocolError(Exception):
    pass


# --------------------------------------------------------------------------- plain framing
def recv_exact(sock, n):
    buf = bytearray(n)
    view = memoryview(buf)
    pos = 0
    while pos < n:
        r = sock.recv_into(view[pos:], n - pos)
        if r == 0:
            raise ConnectionClosed("Соединение закрыто")
        pos += r
    return bytes(buf)


def send_plain(sock, data: bytes):
    sock.sendall(struct.pack(">I", len(data)) + data)


def recv_plain(sock, limit=1024 * 1024):
    (n,) = struct.unpack(">I", recv_exact(sock, 4))
    if n > limit:
        raise ProtocolError("Слишком большой пакет")
    return recv_exact(sock, n)


def send_msg(sock, obj):
    send_plain(sock, json.dumps(obj).encode("utf-8"))


def recv_msg(sock):
    return json.loads(recv_plain(sock).decode("utf-8"))


def tune_socket(sock):
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 2 * 1024 * 1024)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2 * 1024 * 1024)
    except OSError:
        pass


# --------------------------------------------------------------------------- secure channel
class SecureConn:
    """Encrypted, authenticated message channel over a TCP socket.

    Each message = 1 byte kind + payload. Kinds: b"J" json, b"F" frame, b"D" file data.
    """

    def __init__(self, sock, role):
        assert role in ("host", "viewer")
        self.sock = sock
        self.role = role
        self._send_lock = threading.Lock()
        self._send_ctr = 0
        self._recv_ctr = 0
        self.bytes_sent = 0
        self.bytes_recv = 0
        self.closed = False
        self.fingerprint = ""
        tune_socket(sock)

    def handshake(self, timeout=20):
        self.sock.settimeout(timeout)
        priv = X25519PrivateKey.generate()
        pub = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        send_plain(self.sock, PROTO_MAGIC + pub)
        data = recv_plain(self.sock, 1024)
        if len(data) != len(PROTO_MAGIC) + 32 or not data.startswith(PROTO_MAGIC):
            raise ProtocolError("Несовместимая версия программы на другой стороне")
        peer = data[len(PROTO_MAGIC):]
        shared = priv.exchange(X25519PublicKey.from_public_bytes(peer))
        host_pub, viewer_pub = (pub, peer) if self.role == "host" else (peer, pub)
        salt = hashlib.sha256(host_pub + viewer_pub).digest()
        km = HKDF(algorithm=hashes.SHA256(), length=64, salt=salt,
                  info=b"remotedesk session keys v1").derive(shared)
        h2v, v2h = AESGCM(km[:32]), AESGCM(km[32:])
        self._tx, self._rx = (h2v, v2h) if self.role == "host" else (v2h, h2v)
        fp = hashlib.sha256(salt + shared).hexdigest()[:8].upper()
        self.fingerprint = fp[:4] + "-" + fp[4:]
        self.sock.settimeout(None)

    def send(self, kind: bytes, payload: bytes = b""):
        if self.closed:
            raise ConnectionClosed("Соединение закрыто")
        with self._send_lock:
            nonce = self._send_ctr.to_bytes(12, "big")
            self._send_ctr += 1
            ct = self._tx.encrypt(nonce, kind + payload, None)
            try:
                self.sock.sendall(struct.pack(">I", len(ct)) + ct)
            except OSError as e:
                self.closed = True
                raise ConnectionClosed(str(e))
            self.bytes_sent += len(ct) + 4

    def send_json(self, obj):
        self.send(b"J", json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def recv(self):
        try:
            (n,) = struct.unpack(">I", recv_exact(self.sock, 4))
            if n > MAX_FRAME:
                raise ProtocolError("Слишком большой пакет")
            ct = recv_exact(self.sock, n)
        except OSError as e:
            self.closed = True
            raise ConnectionClosed(str(e))
        nonce = self._recv_ctr.to_bytes(12, "big")
        self._recv_ctr += 1
        pt = self._tx_rx_decrypt(nonce, ct)
        self.bytes_recv += n + 4
        return pt[:1], pt[1:]

    def _tx_rx_decrypt(self, nonce, ct):
        try:
            return self._rx.decrypt(nonce, ct, None)
        except Exception:
            raise ProtocolError("Ошибка целостности данных")

    def close(self):
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


# --------------------------------------------------------------------------- helpers
def local_ips():
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    ips.discard("127.0.0.1")
    return sorted(ips)


def is_id(text):
    t = text.replace(" ", "")
    return t.isdigit() and 6 <= len(t) <= 12


def parse_address(text, default_port):
    text = text.strip()
    if text.count(":") == 1:
        host, port = text.rsplit(":", 1)
        return host.strip(), int(port)
    return text, default_port


# --------------------------------------------------------------------------- LAN discovery
def discover_lan(timeout=1.0, target_id=None):
    """Broadcast a discovery request; returns list of {'id','name','ip','port'}."""
    found = {}
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.bind(("", 0))
        req = json.dumps({"t": "discover", "id": target_id}).encode()
        targets = {"255.255.255.255"}
        for ip in local_ips():
            try:
                net = ipaddress.ip_network(ip + "/24", strict=False)
                targets.add(str(net.broadcast_address))
            except ValueError:
                pass
        for t in targets:
            try:
                s.sendto(req, (t, DISCOVERY_PORT))
            except OSError:
                pass
        end = time.time() + timeout
        while True:
            left = end - time.time()
            if left <= 0:
                break
            s.settimeout(left)
            try:
                data, addr = s.recvfrom(4096)
            except (socket.timeout, OSError):
                break
            try:
                msg = json.loads(data.decode())
            except ValueError:
                continue
            if msg.get("t") != "here":
                continue
            entry = {"id": str(msg.get("id")), "name": msg.get("name", ""),
                     "ip": addr[0], "port": int(msg.get("port", DIRECT_PORT))}
            found[entry["id"]] = entry
            if target_id and entry["id"] == target_id:
                break
    finally:
        s.close()
    return list(found.values())


# --------------------------------------------------------------------------- relay (viewer side)
def check_relay_accessible(relay_host, relay_port, timeout=4.0):
    """Test connection to a RemoteDesk relay server. Returns (ok: bool, message: str)."""
    relay_host = (relay_host or "").strip()
    if not relay_host:
        return False, "Адрес сервера не указан"
    try:
        sock = socket.create_connection((relay_host, int(relay_port)), timeout=timeout)
        tune_socket(sock)
        sock.settimeout(timeout)
        send_msg(sock, {"t": "ping"})
        msg = recv_msg(sock)
        try:
            sock.close()
        except OSError:
            pass
        if msg.get("t") == "pong":
            hosts = msg.get("online_hosts", 0)
            return True, f"Сервер онлайн (хостов в сети: {hosts})"
        return True, "Сервер доступен"
    except socket.timeout:
        return False, "Таймаут подключения (проверьте фаервол/порт)"
    except ConnectionRefusedError:
        return False, "Соединение отклонено (проверьте, запущен ли relay)"
    except Exception as e:
        return False, f"Ошибка: {e}"


def relay_connect(relay_host, relay_port, target_id, timeout=20):
    sock = socket.create_connection((relay_host, relay_port), timeout=10)
    try:
        sock.settimeout(timeout)
        send_msg(sock, {"t": "connect", "id": target_id})
        msg = recv_msg(sock)
        if msg.get("t") != "paired":
            raise ConnectionError(msg.get("msg", "Удалённый компьютер недоступен"))
        sock.settimeout(None)
        return sock
    except Exception:
        sock.close()
        raise


def send_wol(mac_address: str):
    """Send Wake-on-LAN magic packet to the given MAC address (e.g. AA:BB:CC:DD:EE:FF)."""
    clean = "".join(c for c in str(mac_address or "") if c in "0123456789abcdefABCDEF")
    if len(clean) != 12:
        raise ValueError("Неверный формат MAC-адреса (пример: AA:BB:CC:DD:EE:FF)")
    packet = b"\xff" * 6 + bytes.fromhex(clean) * 16
    targets = {"255.255.255.255"}
    for ip in local_ips():
        try:
            net = ipaddress.ip_network(ip + "/24", strict=False)
            targets.add(str(net.broadcast_address))
        except ValueError:
            pass
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for t in targets:
            for port in (9, 7):
                try:
                    s.sendto(packet, (t, port))
                except OSError:
                    pass
    finally:
        s.close()
