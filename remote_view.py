"""Read-only mobile access (Cloudflare Tunnel + Home Wi-Fi LAN) for /activity.

Issues an independent high-entropy read-only token stored at
`~/.gemini-local-mcp/mobile_view_token.json` (0600), exchanges `/m/<token>` for
an HMAC-signed `HttpOnly` session cookie, and renders self-contained SVG QR
codes for both the Cloudflare Tunnel HTTPS URL and the local Wi-Fi LAN URL.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import threading
import time
from collections import OrderedDict, deque
from pathlib import Path
from typing import Any

from starlette.requests import Request

MOBILE_COOKIE_NAME = "mcp_view_session"
_TOKEN_DIR = Path.home() / ".gemini-local-mcp"
_TOKEN_FILE = _TOKEN_DIR / "mobile_view_token.json"
_SESSION_TTL_SECONDS = 30 * 86400
_RATE_LIMIT_WINDOW_SECONDS = 60.0
_RATE_LIMIT_MAX_FAILS = 10
_MAX_TRACKED_RATE_KEYS = 1024

_TOKEN_LOCK = threading.Lock()
_RATE_LOCK = threading.Lock()
_CACHED_KEYS: dict[str, str] = {}
_FAILED_ATTEMPTS: OrderedDict[str, deque[float]] = OrderedDict()


_PRIVATE_LAN_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)
_MDNS_LOCAL_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.local$")
_FORBIDDEN_DIRECT_PROXY_HEADERS = (
    "cf-connecting-ip",
    "cf-ray",
    "cf-visitor",
    "tailscale-user-login",
    "tailscale-user-name",
    "tailscale-user-profile-pic",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-real-ip",
    "true-client-ip",
    "forwarded",
    "via",
)


def is_loopback_host(host: str) -> bool:
    """Return True if host is localhost or a loopback IP (including IPv4-mapped IPv6 ::ffff:127.0.0.1)."""
    raw = str(host or "").strip().lower()
    if not raw:
        return False
    if raw == "localhost":
        return True
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    if "%" in raw:
        raw = raw.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(raw)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        return ip.is_loopback
    except ValueError:
        return False


def is_private_lan_ip(host: str) -> bool:
    """Return True strictly for RFC1918 IPv4 or IPv6 ULA/link-local LAN addresses (never loopback/public)."""
    raw = str(host or "").strip().lower()
    if not raw:
        return False
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    if "%" in raw:
        raw = raw.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(raw)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if ip.is_loopback or ip.is_multicast or ip.is_unspecified:
            return False
        return any(ip in net for net in _PRIVATE_LAN_NETWORKS)
    except ValueError:
        return False


def _extract_request_hostname(request: Request) -> str:
    host = (request.headers.get("host") or "").strip().lower()
    if not host:
        return ""
    if host.startswith("["):
        end = host.find("]")
        if end < 0:
            return ""
        rest = host[end + 1:]
        if rest and not (rest.startswith(":") and rest[1:].isdigit()):
            return ""
        return host[: end + 1]
    if ":" in host:
        h, port = host.rsplit(":", 1)
        if not port.isdigit():
            return ""
        return h
    return host


def is_direct_loopback_request(request: Request) -> bool:
    """Return True only for direct (non-proxied) localhost requests with loopback client & Host header."""
    for h in _FORBIDDEN_DIRECT_PROXY_HEADERS:
        if request.headers.get(h):
            return False
    client_host = request.client.host if request.client else ""
    if not is_loopback_host(client_host):
        return False
    hostname = _extract_request_hostname(request)
    return hostname in ("127.0.0.1", "localhost", "[::1]")


def is_direct_lan_request(request: Request) -> bool:
    """Return True only for direct (non-proxied) private-LAN requests with a private-IP or .local Host header."""
    for h in _FORBIDDEN_DIRECT_PROXY_HEADERS:
        if request.headers.get(h):
            return False
    client_host = request.client.host if request.client else ""
    if not is_private_lan_ip(client_host):
        return False
    hostname = _extract_request_hostname(request)
    if not hostname:
        return False
    if is_private_lan_ip(hostname):
        return True
    return bool(_MDNS_LOCAL_HOST_RE.match(hostname.rstrip(".")))


def is_trusted_cf_proxy_request(request: Request) -> bool:
    """Return True only when request arrived from local loopback proxy with Cloudflare Tunnel headers."""
    client_host = request.client.host if request.client else ""
    if not is_loopback_host(client_host):
        return False
    cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()
    cf_ray = (request.headers.get("cf-ray") or "").strip()
    return bool(cf_ip and cf_ray)


def _write_keys_file_locked(keys: dict[str, str]) -> None:
    _TOKEN_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(_TOKEN_DIR, 0o700)
    except OSError:
        pass
    payload = json.dumps(
        {
            "tunnel_token": keys["tunnel_token"],
            "lan_token": keys["lan_token"],
            "session_secret": keys["session_secret"],
            "updated_at": int(time.time()),
        },
        ensure_ascii=False,
    )
    tmp_path = _TOKEN_FILE.with_suffix(".json.tmp")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp_path, _TOKEN_FILE)
        try:
            os.chmod(_TOKEN_FILE, 0o600)
        except OSError:
            pass
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _get_or_create_mobile_keys(rotate: bool = False) -> dict[str, str]:
    global _CACHED_KEYS
    with _TOKEN_LOCK:
        if (
            not rotate
            and _CACHED_KEYS
            and all(len(_CACHED_KEYS.get(k, "")) >= 32 for k in ("tunnel_token", "lan_token", "session_secret"))
        ):
            return dict(_CACHED_KEYS)
        if not rotate and _TOKEN_FILE.is_file():
            try:
                data = json.loads(_TOKEN_FILE.read_text(encoding="utf-8"))
                tunnel_tok = str(data.get("tunnel_token") or "").strip()
                lan_tok = str(data.get("lan_token") or "").strip()
                sess_sec = str(data.get("session_secret") or "").strip()
                if len(tunnel_tok) >= 32 and len(lan_tok) >= 32 and len(sess_sec) >= 32:
                    _CACHED_KEYS = {
                        "tunnel_token": tunnel_tok,
                        "lan_token": lan_tok,
                        "session_secret": sess_sec,
                    }
                    return dict(_CACHED_KEYS)
            except Exception:
                pass
        keys = {
            "tunnel_token": secrets.token_urlsafe(32),
            "lan_token": secrets.token_urlsafe(32),
            "session_secret": secrets.token_urlsafe(32),
        }
        _write_keys_file_locked(keys)
        _CACHED_KEYS = keys
        return dict(keys)


def get_or_create_mobile_token(rotate: bool = False) -> str:
    """Return tunnel_token (or rotate all three channel/session keys atomically)."""
    return _get_or_create_mobile_keys(rotate=rotate)["tunnel_token"]


def verify_mobile_token(candidate: str, request: Request | None = None) -> bool:
    """Channel-bound token verification: Tunnel requests require tunnel_token; direct LAN/loopback requires lan_token."""
    cand = str(candidate or "").strip()
    if len(cand) < 32 or len(cand) > 128:
        return False
    keys = _get_or_create_mobile_keys(rotate=False)
    if request is not None:
        if is_trusted_cf_proxy_request(request):
            return hmac.compare_digest(cand, keys["tunnel_token"])
        if is_direct_lan_request(request) or is_direct_loopback_request(request):
            return hmac.compare_digest(cand, keys["lan_token"])
        return False
    return hmac.compare_digest(cand, keys["tunnel_token"])


def _client_rate_key(request: Request) -> str:
    if is_trusted_cf_proxy_request(request):
        cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()
        return f"cf:{cf_ip[:64]}"
    host = request.client.host if request.client else "unknown"
    return f"ip:{host[:64]}"


def is_rate_limited(request: Request) -> bool:
    key = _client_rate_key(request)
    now = time.monotonic()
    with _RATE_LOCK:
        dq = _FAILED_ATTEMPTS.get(key)
        if not dq:
            return False
        while dq and (now - dq[0]) > _RATE_LIMIT_WINDOW_SECONDS:
            dq.popleft()
        if not dq:
            _FAILED_ATTEMPTS.pop(key, None)
            return False
        return len(dq) >= _RATE_LIMIT_MAX_FAILS


def record_auth_failure(request: Request) -> None:
    key = _client_rate_key(request)
    now = time.monotonic()
    with _RATE_LOCK:
        dq = _FAILED_ATTEMPTS.get(key)
        if dq is None:
            while len(_FAILED_ATTEMPTS) >= _MAX_TRACKED_RATE_KEYS:
                _FAILED_ATTEMPTS.popitem(last=False)
            dq = deque()
            _FAILED_ATTEMPTS[key] = dq
        else:
            _FAILED_ATTEMPTS.move_to_end(key)
        while dq and (now - dq[0]) > _RATE_LIMIT_WINDOW_SECONDS:
            dq.popleft()
        dq.append(now)


def _request_channel(request: Request | None) -> str:
    if request is not None and is_trusted_cf_proxy_request(request):
        return "tunnel"
    return "lan"


def make_session_cookie_value(
    request: Request | None = None,
    ttl_seconds: int = _SESSION_TTL_SECONDS,
) -> str:
    secret = _get_or_create_mobile_keys(rotate=False)["session_secret"]
    channel = _request_channel(request)
    exp = int(time.time()) + max(300, int(ttl_seconds))
    sig = hmac.new(
        secret.encode("utf-8"),
        f"mcp-view-v2:{channel}:{exp}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:32]
    return f"{exp}.{sig}"


def is_valid_session_cookie(
    raw_value: str,
    request: Request | None = None,
    *,
    expected_channel: str | None = None,
) -> bool:
    val = str(raw_value or "").strip()
    if "." not in val or len(val) > 80:
        return False
    exp_str, sig = val.split(".", 1)
    if not exp_str.isdigit() or len(sig) != 32:
        return False
    exp = int(exp_str)
    if exp < int(time.time()):
        return False
    secret = _get_or_create_mobile_keys(rotate=False)["session_secret"]
    channel = expected_channel or _request_channel(request)
    expected_sig = hmac.new(
        secret.encode("utf-8"),
        f"mcp-view-v2:{channel}:{exp}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:32]
    return hmac.compare_digest(sig, expected_sig)


def is_authorized_readonly_viewer(request: Request) -> bool:
    raw = request.cookies.get(MOBILE_COOKIE_NAME) or ""
    if not raw:
        return False
    return is_valid_session_cookie(raw, request)


def is_authorized_lan_editor(request: Request) -> bool:
    """Return True only for authenticated direct-LAN requests with a LAN-scoped session cookie."""
    if not is_direct_lan_request(request):
        return False
    raw = request.cookies.get(MOBILE_COOKIE_NAME) or ""
    if not raw:
        return False
    return is_valid_session_cookie(raw, request, expected_channel="lan")


def is_https_request(request: Request) -> bool:
    client_host = request.client.host if request.client else ""
    if is_loopback_host(client_host):
        xfp = (request.headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
        if xfp == "https":
            return True
        cf_vis = (request.headers.get("cf-visitor") or "").lower()
        if '"https"' in cf_vis:
            return True
    return str(request.url.scheme or "").lower() == "https"


def _detect_tunnel_hostname(port: int = 8765) -> str:
    cfg = Path.home() / ".cloudflared" / "config.yml"
    if not cfg.is_file():
        return ""
    try:
        lines = cfg.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return ""
    current_host = ""
    port_pat = re.compile(rf"https?://(?:127\.0\.0\.1|localhost):{int(port)}(?:/|$)")
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m_host = re.match(r"^-?\s*hostname:\s*([A-Za-z0-9.-]+)\s*$", line)
        if m_host:
            current_host = m_host.group(1).strip()
            continue
        m_svc = re.match(r"^-?\s*service:\s*(\S+)\s*$", line)
        if m_svc and current_host:
            svc = m_svc.group(1).strip().strip("'\"")
            if port_pat.search(svc):
                return current_host
            current_host = ""
    return ""


def _detect_lan_ipv4() -> str:
    """Detect the active Wi-Fi / Ethernet RFC1918 IPv4 address (skipping VPN utun interfaces)."""
    for iface in ("en0", "en1", "en2", "en3"):
        try:
            r = subprocess.run(
                ["ipconfig", "getifaddr", iface],
                capture_output=True,
                text=True,
                timeout=1.5,
            )
            ip_str = (r.stdout or "").strip()
            if ip_str:
                ip_obj = ipaddress.IPv4Address(ip_str)
                if ip_obj.is_private and not ip_obj.is_loopback and not ip_obj.is_link_local:
                    return ip_str
        except Exception:
            pass

    # Fallback: parse ifconfig excluding lo0 / utun / bridge
    try:
        r = subprocess.run(["ifconfig"], capture_output=True, text=True, timeout=2.0)
        cur_iface = ""
        for line in (r.stdout or "").splitlines():
            if line and not line[0].isspace() and ":" in line:
                cur_iface = line.split(":", 1)[0].strip()
                continue
            if cur_iface.startswith(("en", "eth", "wlan")):
                m = re.search(r"\binet\s+(\d+\.\d+\.\d+\.\d+)\b", line)
                if m:
                    ip_str = m.group(1)
                    ip_obj = ipaddress.IPv4Address(ip_str)
                    if ip_obj.is_private and not ip_obj.is_loopback and not ip_obj.is_link_local:
                        return ip_str
    except Exception:
        pass

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.168.1.1", 80))
            ip_str = s.getsockname()[0]
            ip_obj = ipaddress.IPv4Address(ip_str)
            if ip_obj.is_private and not ip_obj.is_loopback:
                return ip_str
    except Exception:
        pass
    return ""


# ---------------------------------------------------------------------------
# Zero-dependency pure-Python QR Code (Byte mode, EC Level L, Versions 1..10)
# ---------------------------------------------------------------------------

_QR_EC_L_SPECS: list[tuple[int, int, int, int, int, int, int]] = [
    # (ver, total_cw, ec_per_block, g1_blocks, g1_data, g2_blocks, g2_data)
    (1, 26, 7, 1, 19, 0, 0),
    (2, 44, 10, 1, 34, 0, 0),
    (3, 70, 15, 1, 55, 0, 0),
    (4, 100, 20, 1, 80, 0, 0),
    (5, 134, 26, 1, 108, 0, 0),
    (6, 172, 18, 2, 68, 0, 0),
    (7, 196, 20, 2, 78, 0, 0),
    (8, 242, 24, 2, 97, 0, 0),
    (9, 292, 30, 2, 116, 0, 0),
    (10, 346, 18, 2, 68, 2, 69),
]

_QR_ALIGN_POS: dict[int, list[int]] = {
    1: [],
    2: [6, 18],
    3: [6, 22],
    4: [6, 26],
    5: [6, 30],
    6: [6, 34],
    7: [6, 22, 38],
    8: [6, 24, 42],
    9: [6, 26, 46],
    10: [6, 28, 50],
}

_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_gen_poly(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        nxt = [0] * (len(poly) + 1)
        factor = _GF_EXP[i]
        for j, coeff in enumerate(poly):
            nxt[j] ^= coeff
            nxt[j + 1] ^= _gf_mul(coeff, factor)
        poly = nxt
    return poly


def _rs_remainder(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_gen_poly(ec_len)
    res = list(data) + [0] * ec_len
    for i in range(len(data)):
        coef = res[i]
        if coef != 0:
            for j in range(1, len(gen)):
                res[i + j] ^= _gf_mul(gen[j], coef)
    return res[len(data):]


def _encode_qr_matrix(text: str) -> list[list[bool]]:
    raw = text.encode("utf-8")
    spec = None
    for s in _QR_EC_L_SPECS:
        ver, _tot, _ec, g1b, g1d, g2b, g2d = s
        cap_bytes = g1b * g1d + g2b * g2d
        count_bits = 8 if ver <= 9 else 16
        needed_bits = 4 + count_bits + len(raw) * 8
        if (needed_bits + 7) // 8 <= cap_bytes:
            spec = s
            break
    if spec is None:
        raise ValueError("QR payload too long")

    ver, _tot, ec_len, g1b, g1d, g2b, g2d = spec
    data_cap = g1b * g1d + g2b * g2d
    count_bits = 8 if ver <= 9 else 16

    bits: list[int] = []
    def push(val: int, nbits: int) -> None:
        for shift in range(nbits - 1, -1, -1):
            bits.append((val >> shift) & 1)

    push(0b0100, 4)  # Byte mode
    push(len(raw), count_bits)
    for b in raw:
        push(b, 8)
    # Terminator
    term = min(4, data_cap * 8 - len(bits))
    push(0, term)
    while len(bits) % 8 != 0:
        bits.append(0)
    codewords = [
        sum(bits[i + k] << (7 - k) for k in range(8))
        for i in range(0, len(bits), 8)
    ]
    pad_bytes = (0xEC, 0x11)
    pidx = 0
    while len(codewords) < data_cap:
        codewords.append(pad_bytes[pidx & 1])
        pidx += 1

    # Split blocks & compute RS EC
    blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    pos = 0
    for count, size in ((g1b, g1d), (g2b, g2d)):
        for _ in range(count):
            blk = codewords[pos : pos + size]
            pos += size
            blocks.append(blk)
            ec_blocks.append(_rs_remainder(blk, ec_len))

    interleaved: list[int] = []
    max_data = max(len(b) for b in blocks)
    for i in range(max_data):
        for b in blocks:
            if i < len(b):
                interleaved.append(b[i])
    for i in range(ec_len):
        for eb in ec_blocks:
            interleaved.append(eb[i])

    size = ver * 4 + 17
    grid: list[list[bool | None]] = [[None] * size for _ in range(size)]
    is_func = [[False] * size for _ in range(size)]

    def set_func(r: int, c: int, val: bool) -> None:
        if 0 <= r < size and 0 <= c < size:
            grid[r][c] = val
            is_func[r][c] = True

    # Finder patterns + separators
    for fr, fc in ((0, 0), (0, size - 7), (size - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = fr + dr, fc + dc
                if 0 <= r < size and 0 <= c < size:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6
                    on_border = dr in (0, 6) or dc in (0, 6)
                    in_center = 2 <= dr <= 4 and 2 <= dc <= 4
                    set_func(r, c, in_outer and (on_border or in_center))

    # Alignment patterns
    apos = _QR_ALIGN_POS[ver]
    for ar in apos:
        for ac in apos:
            if is_func[ar][ac]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    set_func(ar + dr, ac + dc, max(abs(dr), abs(dc)) != 1)

    # Timing patterns
    for i in range(8, size - 8):
        if not is_func[6][i]:
            set_func(6, i, i % 2 == 0)
        if not is_func[i][6]:
            set_func(i, 6, i % 2 == 0)

    # Dark module + reserve format info areas
    set_func(size - 8, 8, True)
    for i in range(9):
        if not is_func[8][i]:
            set_func(8, i, False)
        if not is_func[i][8]:
            set_func(i, 8, False)
    for i in range(8):
        set_func(8, size - 1 - i, False)
        set_func(size - 1 - i, 8, False)

    # Version info for v7..v10
    if ver >= 7:
        vrem = ver
        for _ in range(12):
            vrem = (vrem << 1) ^ (0x1F25 if (vrem >> 11) & 1 else 0)
        vbits = (ver << 12) | vrem
        for i in range(18):
            bit = bool((vbits >> i) & 1)
            a, b = size - 11 + (i % 3), i // 3
            set_func(a, b, bit)
            set_func(b, a, bit)

    # Place data bits with mask 0 ((r + c) % 2 == 0)
    data_bits = [(cw >> s) & 1 for cw in interleaved for s in range(7, -1, -1)]
    bit_idx = 0
    upward = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for c in (col, col - 1):
                if not is_func[r][c]:
                    b = bool(data_bits[bit_idx]) if bit_idx < len(data_bits) else False
                    bit_idx += 1
                    # Mask 0: (r + c) % 2 == 0
                    if (r + c) % 2 == 0:
                        b = not b
                    grid[r][c] = b
        upward = not upward
        col -= 2

    # Format info: EC Level L (01) + Mask 0 (000) -> 0b01000 = 8
    fmt_data = 0b01000
    frem = fmt_data
    for _ in range(10):
        frem = (frem << 1) ^ (0x537 if (frem >> 9) & 1 else 0)
    fmt_bits = ((fmt_data << 10) | frem) ^ 0x5412

    for i in range(6):
        grid[8][i] = bool((fmt_bits >> (14 - i)) & 1)
    grid[8][7] = bool((fmt_bits >> 8) & 1)
    grid[8][8] = bool((fmt_bits >> 7) & 1)
    grid[7][8] = bool((fmt_bits >> 6) & 1)
    for i in range(6):
        grid[5 - i][8] = bool((fmt_bits >> (5 - i)) & 1)

    for i in range(8):
        grid[8][size - 1 - i] = bool((fmt_bits >> i) & 1)
    for i in range(7):
        grid[size - 7 + i][8] = bool((fmt_bits >> (14 - i)) & 1)

    return [[bool(cell) for cell in row] for row in grid]


def render_qr_svg(text: str, *, quiet: int = 4) -> str:
    if not text:
        return ""
    matrix = _encode_qr_matrix(text)
    n = len(matrix)
    dim = n + quiet * 2
    parts = []
    for r, row in enumerate(matrix):
        y = r + quiet
        for c, val in enumerate(row):
            if val:
                parts.append(f"M{c + quiet},{y}h1v1h-1z")
    path_d = "".join(parts)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" '
        f'width="168" height="168" shape-rendering="crispEdges" role="img" aria-label="QR Code">'
        f'<rect width="{dim}" height="{dim}" fill="#ffffff"/>'
        f'<path d="{path_d}" fill="#111827"/>'
        f"</svg>"
    )


def get_mobile_access_info(*, port: int = 8765, lan_bound: bool = False) -> dict[str, Any]:
    keys = _get_or_create_mobile_keys(rotate=False)
    tunnel_host = _detect_tunnel_hostname(port=port)
    lan_ip = _detect_lan_ipv4()
    tunnel_url = f"https://{tunnel_host}/m/{keys['tunnel_token']}" if tunnel_host else ""
    lan_url = f"http://{lan_ip}:{int(port)}/m/{keys['lan_token']}" if lan_ip else ""
    return {
        "tunnel_url": tunnel_url,
        "lan_url": lan_url,
        "lan_ip": lan_ip,
        "port": int(port),
        "lan_bound": bool(lan_bound),
        "tunnel_qr_svg": render_qr_svg(tunnel_url) if tunnel_url else "",
        "lan_qr_svg": render_qr_svg(lan_url) if lan_url else "",
    }
