"""Internet connectivity helpers: WAN IP resolution and automatic UPnP port forwarding."""
import re
import socket
import struct
import threading
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

SSDP_ADDR = "239.255.255.250"
SSDP_PORT = 1900

WAN_IP_SERVICES = [
    "https://api.ipify.org",
    "https://icanhazip.com",
    "https://ifconfig.me/ip",
    "https://checkip.amazonaws.com",
]


def get_wan_ip(timeout=3.0):
    """Fetches the public WAN IPv4 address from reliable HTTPS endpoints."""
    for url in WAN_IP_SERVICES:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "RemoteDesk/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                ip = resp.read().decode("utf-8").strip()
                if re.match(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$", ip):
                    return ip
        except Exception:
            continue
    return None


def _get_local_ip_for(target_ip="8.8.8.8"):
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect((target_ip, 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


def forward_port_upnp(port=7070, desc="RemoteDesk", timeout=2.5):
    """Attempts to automatically open TCP `port` on the local router using UPnP (IGD).

    Returns (success: bool, message: str).
    """
    local_ip = _get_local_ip_for()
    if local_ip.startswith("127."):
        return False, "Локальный интерфейс не найден"

    # 1. Discover router via SSDP M-SEARCH
    ssdp_request = (
        "M-SEARCH * HTTP/1.1\r\n"
        f"HOST: {SSDP_ADDR}:{SSDP_PORT}\r\n"
        'MAN: "ssdp:discover"\r\n'
        "MX: 2\r\n"
        "ST: urn:schemas-upnp-org:device:InternetGatewayDevice:1\r\n\r\n"
    ).encode()

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    location = None
    try:
        sock.sendto(ssdp_request, (SSDP_ADDR, SSDP_PORT))
        # Also try WANIPConnection directly
        wan_req = ssdp_request.replace(b"InternetGatewayDevice:1", b"service:WANIPConnection:1")
        sock.sendto(wan_req, (SSDP_ADDR, SSDP_PORT))

        while True:
            data, _ = sock.recvfrom(4096)
            text = data.decode("utf-8", errors="ignore")
            for line in text.splitlines():
                if line.upper().startswith("LOCATION:"):
                    location = line.split(":", 1)[1].strip()
                    break
            if location:
                break
    except (socket.timeout, OSError):
        pass
    finally:
        sock.close()

    if not location:
        return False, "UPnP на роутере не отвечает"

    # 2. Fetch router XML description
    try:
        req = urllib.request.Request(location, headers={"User-Agent": "RemoteDesk/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            desc_xml = resp.read()
    except Exception as e:
        return False, f"Ошибка чтения XML роутера: {e}"

    # 3. Find WANIPConnection or WANPPPConnection control URL
    control_url = None
    service_type = None
    try:
        root = ET.fromstring(desc_xml)
        ns = "{urn:schemas-upnp-org:device-1-0}"
        for s in root.iter(f"{ns}service"):
            st = s.find(f"{ns}serviceType")
            cu = s.find(f"{ns}controlURL")
            if st is not None and cu is not None:
                if "WANIPConnection" in st.text or "WANPPPConnection" in st.text:
                    service_type = st.text
                    control_url = urllib.parse.urljoin(location, cu.text)
                    break
    except Exception:
        pass

    if not control_url or not service_type:
        return False, "Сервис проброса портов не найден в роутере"

    # 4. Send AddPortMapping SOAP request
    soap_body = f"""<?xml version="1.0"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
<s:Body>
<u:AddPortMapping xmlns:u="{service_type}">
    <NewRemoteHost></NewRemoteHost>
    <NewExternalPort>{port}</NewExternalPort>
    <NewProtocol>TCP</NewProtocol>
    <NewInternalPort>{port}</NewInternalPort>
    <NewInternalClient>{local_ip}</NewInternalClient>
    <NewEnabled>1</NewEnabled>
    <NewPortMappingDescription>{desc}</NewPortMappingDescription>
    <NewLeaseDuration>0</NewLeaseDuration>
</u:AddPortMapping>
</s:Body>
</s:Envelope>""".encode("utf-8")

    soap_headers = {
        "SOAPAction": f'"{service_type}#AddPortMapping"',
        "Content-Type": 'text/xml; charset="utf-8"',
        "Content-Length": str(len(soap_body)),
        "User-Agent": "RemoteDesk/1.0",
    }

    try:
        req = urllib.request.Request(control_url, data=soap_body, headers=soap_headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                return True, f"Порт {port} успешно открыт на роутере (UPnP)"
    except Exception as e:
        return False, f"Роутер отклонил UPnP: {e}"

    return False, "Не удалось открыть порт"
