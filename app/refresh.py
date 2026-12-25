#!/usr/bin/env python3
"""iptv-epg: 重放 IPTV EPG 认证，刷新 token，生成 live.m3u / live-full.m3u / epg.xml。

运行身份：uid 1005 (billw)。依赖：python3 标准库 + openssh-client（读取路由器 br-iptv IP）。
"""

from __future__ import annotations

import gzip
import html
import http.cookiejar
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape as xml_escape
from xml.sax.saxutils import quoteattr

CST = timezone(timedelta(hours=8))
UA = (
    "Mozilla/5.0 (X11; Linux x86_64; Fhbw2.0) AppleWebKit/534.24 "
    "(KHTML, like Gecko) Safari/534.24 chromium/webkit"
)

EPG_BASE = os.environ.get("EPG_BASE", "http://10.136.0.43:8080").rstrip("/")
RTP2HTTPD_BASE = os.environ.get("RTP2HTTPD_BASE", "http://192.168.10.1:4022").rstrip("/")
GROUP_SOURCE = os.environ.get("EPG_GROUP_SOURCE", "http://192.168.10.66:8080/iptv.m3u")
OUT_DIR = os.environ.get("EPG_OUT_DIR", "/out")
CACHE_DIR = os.environ.get("EPG_CACHE_DIR", "/app/cache")
CONFIG_PATH = os.environ.get("EPG_CONFIG", "/app/config/iptv-epg.conf")
SSH_KEY = os.environ.get("EPG_SSH_KEY", "/app/ssh/id_ed25519")
SSH_KNOWN_HOSTS = os.environ.get("EPG_SSH_KNOWN_HOSTS", "/app/ssh/known_hosts")
ROUTER = os.environ.get("EPG_ROUTER", "root@192.168.10.1")

REFRESH_INTERVAL = int(os.environ.get("EPG_REFRESH_INTERVAL", "14400"))
RETRY_INTERVAL = int(os.environ.get("EPG_RETRY_INTERVAL", "300"))
IP_CHECK_INTERVAL = int(os.environ.get("EPG_BR_IP_CHECK_INTERVAL", "300"))
MIN_EPG_CHANNELS = int(os.environ.get("EPG_MIN_CHANNELS", "120"))
EPG_DELAY = float(os.environ.get("EPG_CHANNEL_DELAY", "0.15"))
ADMIN_LISTEN = os.environ.get("EPG_ADMIN_LISTEN", "0.0.0.0")
ADMIN_PORT = int(os.environ.get("EPG_ADMIN_PORT", "8088"))
LOG_FILE = os.environ.get("EPG_LOG_FILE", os.path.join(CACHE_DIR, "refresh.log"))
STATUS_FILE = os.environ.get("EPG_STATUS_FILE", os.path.join(CACHE_DIR, "status.json"))
LOG_MAX_BYTES = 1_000_000
LOG_BUFFER_SIZE = 1000

AUTH_EASIP = "218.24.36.141"
AUTH_Q = "easip=218.24.36.141&ipVersion=4&networkid=1&serterminalno=46"
EXTVLCOPT_LINES = [
    "#EXTVLCOPT:network-caching=1000",
    "#EXTVLCOPT:http-reconnect=true",
]


_LOG_LOCK = threading.Lock()
_LOG_BUFFER: deque[str] = deque(maxlen=LOG_BUFFER_SIZE)


def _load_log_tail() -> None:
    """启动时载入最近日志，便于重启后仍可查看。"""
    try:
        with open(LOG_FILE, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 128 * 1024))
            data = f.read().decode("utf-8", "replace")
        for line in data.splitlines()[-LOG_BUFFER_SIZE:]:
            _LOG_BUFFER.append(line)
    except OSError:
        pass


def log(msg: str) -> None:
    global LOG_BUFFER_SIZE
    ts = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    with _LOG_LOCK:
        print(line, flush=True)
        _LOG_BUFFER.append(line)
        try:
            os.makedirs(os.path.dirname(LOG_FILE) or ".", exist_ok=True)
            if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > LOG_MAX_BYTES:
                backup = LOG_FILE + ".1"
                try:
                    os.replace(LOG_FILE, backup)
                except OSError:
                    pass
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


def iso_from_ts(ts: float | None) -> str | None:
    if not ts:
        return None
    return datetime.fromtimestamp(ts, CST).strftime("%Y-%m-%d %H:%M:%S")


def ts_from_iso(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=CST).timestamp()
    except ValueError:
        return None


def get_logs(lines: int = 200) -> list[str]:
    lines = max(1, min(LOG_BUFFER_SIZE, lines))
    with _LOG_LOCK:
        items = list(_LOG_BUFFER)
    return items[-lines:]


# --------------------------------------------------------------------------- #
# 配置与 SSH
# --------------------------------------------------------------------------- #
def load_config() -> dict[str, str]:
    conf: dict[str, str] = {}
    with open(CONFIG_PATH, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].strip()
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            conf[key.strip()] = value
    for key in ("USERID", "STBID", "AUTHENTICATOR"):
        if not conf.get(key):
            raise RuntimeError(f"config incomplete: missing {key}")
    return conf


def read_br_ip() -> str | None:
    cmd = [
        "ssh",
        "-i", SSH_KEY,
        "-o", "IdentitiesOnly=yes",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", f"UserKnownHostsFile={SSH_KNOWN_HOSTS}",
        "-o", "ConnectTimeout=8",
        ROUTER,
        "ip -4 -o addr show br-iptv",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    except Exception as exc:  # noqa: BLE001
        log(f"ssh error: {exc}")
        return None
    if proc.returncode != 0:
        log(f"ssh failed rc={proc.returncode}: {proc.stderr.strip()[:200]}")
        return None
    match = re.search(r"inet (\d+\.\d+\.\d+\.\d+)/", proc.stdout)
    return match.group(1) if match else None


# --------------------------------------------------------------------------- #
# HTTP 会话
# --------------------------------------------------------------------------- #
class HttpSession:
    def __init__(self) -> None:
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar)
        )

    def request(
        self,
        url: str,
        *,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: int = 20,
    ) -> bytes:
        req = urllib.request.Request(url, data=data, headers=headers or {})
        resp = self.opener.open(req, timeout=timeout)
        raw = resp.read()
        if (resp.headers.get("Content-Encoding") or "").lower() == "gzip":
            raw = gzip.decompress(raw)
        return raw


def epg_login(conf: dict[str, str], stbip: str) -> tuple[HttpSession, str, str, list[dict]]:
    """重放 6 步 EPG 认证 + 频道列表，返回 (session, token, token_expires, channels)。"""
    session = HttpSession()
    stb_type = conf.get("STB_TYPE", "HG680-L")

    # 1) auth.jsp
    auth_url = f"{EPG_BASE}/iptvepg/platform/auth.jsp?{AUTH_Q}"
    auth_body = urllib.parse.urlencode(
        {
            "UserID": conf["USERID"],
            "Authenticator": conf["AUTHENTICATOR"],
            "StbIP": stbip,
        }
    ).encode()
    raw = session.request(
        auth_url,
        data=auth_body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": f"http://{AUTH_EASIP}:8080",
            "X-Requested-With": "com.fiberhome.iptv",
            "User-Agent": UA,
        },
        timeout=15,
    )
    auth_text = raw.decode("gb18030", "replace")
    m = re.search(r"jsSetConfig\('UserToken','([^']+)'\)", auth_text)
    if not m:
        raise RuntimeError("auth failed: no UserToken in response")
    token = m.group(1)
    mexp = re.search(r"jsSetConfig\('TokenExpiredTime','([^']*)'\)", auth_text)
    token_expires = mexp.group(1) if mexp else ""

    # 2) index.jsp
    idx_q = urllib.parse.urlencode(
        {
            "UserGroupNMB": "1012",
            "EPGGroupNMB": "1012",
            "UserToken": token,
            "UserID": conf["USERID"],
            "STBID": conf["STBID"],
            "easip": AUTH_EASIP,
            "networkid": "1",
            "loadbalanced": "-1",
        }
    )
    idx_url = f"{EPG_BASE}/iptvepg/function/index.jsp?{idx_q}"
    auth_ref = f"http://{AUTH_EASIP}:8080/iptvepg/platform/auth.jsp?{AUTH_Q}"
    session.request(
        idx_url,
        headers={
            "Referer": auth_ref,
            "X-Requested-With": "com.fiberhome.iptv",
            "User-Agent": UA,
        },
        timeout=15,
    )

    # 3) funcportalauth.jsp
    fun_body = urllib.parse.urlencode(
        {
            "UserToken": token,
            "UserID": conf["USERID"],
            "STBID": conf["STBID"],
            "stbinfo": "",
            "prmid": "",
            "easip": AUTH_EASIP,
            "networkid": "1",
            "stbtype": stb_type,
            "drmsupplier": "",
        }
    ).encode()
    session.request(
        f"{EPG_BASE}/iptvepg/function/funcportalauth.jsp",
        data=fun_body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": EPG_BASE,
            "Referer": idx_url,
            "X-Requested-With": "com.fiberhome.iptv",
            "User-Agent": UA,
        },
        timeout=15,
    )

    # 4) frame.jsp
    session.request(
        f"{EPG_BASE}/iptvepg/function/frame.jsp",
        headers={
            "Referer": f"{EPG_BASE}/iptvepg/function/funcportalauth.jsp",
            "X-Requested-With": "com.fiberhome.iptv",
            "User-Agent": UA,
        },
        timeout=15,
    )

    # 5) frameset_judger.jsp
    session.request(
        f"{EPG_BASE}/iptvepg/function/frameset_judger.jsp",
        data=b"picturetype=1%2C3%2C5",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": EPG_BASE,
            "Referer": f"{EPG_BASE}/iptvepg/function/frame.jsp",
            "X-Requested-With": "com.fiberhome.iptv",
            "User-Agent": UA,
        },
        timeout=15,
    )

    # 6) frameset_builder.jsp
    builder_body = (
        b"MAIN_WIN_SRC=%2Fiptvepg%2Fframe1004%2Fchannel_start.jsp%3Ftempno%3D-1"
        b"&NEED_UPDATE_STB=1&BUILD_ACTION=FRAMESET_BUILDER&hdmistatus=undefined"
    )
    raw6 = session.request(
        f"{EPG_BASE}/iptvepg/function/frameset_builder.jsp",
        data=builder_body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": EPG_BASE,
            "Referer": f"{EPG_BASE}/iptvepg/function/frameset_judger.jsp",
            "X-Requested-With": "com.fiberhome.iptv",
            "User-Agent": UA,
        },
        timeout=20,
    )
    text6 = raw6.decode("gb18030", "replace")
    channels = parse_channels(text6)
    if len(channels) < 100:
        raise RuntimeError(f"too few channels in frameset_builder: {len(channels)}")
    return session, token, token_expires, channels


def parse_channels(text: str) -> list[dict]:
    channels: list[dict] = []
    seen: set[str] = set()
    for line in text.splitlines():
        if "jsSetConfig(" not in line or 'ChannelID="' not in line:
            continue

        def field(key: str) -> str:
            mm = re.search(re.escape(key) + r'="([^"]*)"', line)
            return mm.group(1) if mm else ""

        cid = field("ChannelID")
        name = field("ChannelName")
        if not cid or not name or cid in seen:
            continue
        seen.add(cid)
        channels.append(
            {
                "id": cid,
                "name": name,
                "usernum": field("UserChannelID"),
                "igmp": field("ChannelURL"),
                "rtsp": field("TimeShiftURL"),
            }
        )
    return channels


# --------------------------------------------------------------------------- #
# 节目单
# --------------------------------------------------------------------------- #
def fetch_programmes(
    session: HttpSession, channel: dict, today_str: str, channelname: str | None = None
) -> list[dict]:
    q = {
        "channelid": channel["id"],
        "channelname": channelname if channelname is not None else channel["name"],
        "columnid": "01",
        "mixno": channel["usernum"],
        "preview": "0",
        "isIppv": "0",
        "startTime": "undefined",
        "endTime": "undefined",
    }
    qs = urllib.parse.urlencode(q, quote_via=urllib.parse.quote)
    url = f"{EPG_BASE}/iptvepg/frame1004/tj_control_transit_play.jsp?{qs}"
    ref_q = urllib.parse.urlencode(
        {k: q[k] for k in ("channelid", "channelname", "columnid", "mixno")},
        quote_via=urllib.parse.quote,
    )
    referer = (
        f"{EPG_BASE}/iptvepg/frame1004/control_transit_play.jsp?{ref_q}"
        "&preview=0&isIppv=0&startTime=undefined&endTime=undefined"
    )
    raw = session.request(
        url,
        headers={
            "Referer": referer,
            "X-Requested-With": "com.fiberhome.iptv",
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
            "Accept-Language": "zh-CN,en-US;q=0.8",
            "Accept-Encoding": "gzip,deflate",
        },
        timeout=15,
    )
    text = raw.decode("gb18030", "replace")
    return parse_programmes(text, today_str)


def parse_programmes(text: str, today_str: str) -> list[dict]:
    base = datetime.strptime(today_str, "%Y-%m-%d").replace(tzinfo=CST)
    blocks = text.split("var tempObj_jmd = {};")[1:]
    programmes: list[dict] = []
    seen: set[tuple] = set()
    for block in blocks:
        fields = dict(
            re.findall(r'tempObj_jmd\.([A-Za-z0-9_]+)\s*=\s*"([^"]*)"', block)
        )
        name = html.unescape(
            fields.get("progName") or fields.get("progNameSplit") or ""
        ).strip()
        st = fields.get("startTimeStr") or fields.get("progStartTime") or ""
        et = fields.get("endTimeStr") or fields.get("progEndTime") or ""
        if not name or not re.match(r"^\d{2}:\d{2}$", st) or not re.match(r"^\d{2}:\d{2}$", et):
            continue
        sh, sm = int(st[:2]), int(st[3:])
        eh, em = int(et[:2]), int(et[3:])
        if sh >= 24 or eh >= 24:
            continue
        start = base.replace(hour=sh, minute=sm)
        end = base.replace(hour=eh, minute=em)
        if end <= start:
            end = end + timedelta(days=1)
        key = (start, end, name)
        if key in seen:
            continue
        seen.add(key)
        programmes.append({"start": start, "end": end, "name": name})
    programmes.sort(key=lambda p: (p["start"], p["end"]))
    return programmes


def xmltv_time(dt: datetime) -> str:
    return dt.astimezone(CST).strftime("%Y%m%d%H%M%S") + " +0800"


def build_xmltv(channels: list[dict], progs_by_id: dict[str, list[dict]]) -> bytes:
    out = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<tv generator-info-name="iptv-epg" source-info-name="IPTV EPG" date="{datetime.now(CST).strftime("%Y%m%d%H%M%S")} +0800">',
    ]
    for ch in channels:
        out.append(f"  <channel id={quoteattr(ch['id'])}>")
        out.append(f"    <display-name>{xml_escape(ch['display_name'])}</display-name>")
        out.append("  </channel>")
    for ch in channels:
        for prog in progs_by_id.get(ch["id"], []):
            out.append(
                f'  <programme start="{xmltv_time(prog["start"])}" stop="{xmltv_time(prog["end"])}" '
                f"channel={quoteattr(ch['id'])}>"
            )
            out.append(f'    <title lang="zh">{xml_escape(prog["name"])}</title>')
            out.append("  </programme>")
    out.append("</tv>")
    text = "\n".join(out) + "\n"
    ET.fromstring(text)  # 校验 XML 合法
    return text.encode("utf-8")


# --------------------------------------------------------------------------- #
# 分组参考 iptv.m3u
# --------------------------------------------------------------------------- #
def parse_reference(text: str) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    attrs: dict[str, str] | None = None
    for raw in text.lstrip("\ufeff").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF"):
            attrs = dict(re.findall(r'([A-Za-z0-9_-]+)="([^"]*)"', line))
            if "tvg-name" not in attrs and "," in line:
                attrs["tvg-name"] = line.rsplit(",", 1)[-1].strip()
        elif line.startswith("#"):
            continue
        elif attrs is not None:
            attrs["url"] = line
            entries.append(attrs)
            attrs = None
    return entries


def fetch_reference() -> tuple[list[dict[str, str]], str]:
    cache_path = os.path.join(CACHE_DIR, "iptv.m3u")
    try:
        sess = HttpSession()
        raw = sess.request(
            GROUP_SOURCE, headers={"User-Agent": "iptv-epg/1.0"}, timeout=8
        )
        text = raw.decode("utf-8-sig")
        entries = parse_reference(text)
        if len(entries) < 50:
            raise RuntimeError(f"too few entries ({len(entries)})")
        try:
            os.makedirs(CACHE_DIR, exist_ok=True)
            tmp = cache_path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(raw)
            os.replace(tmp, cache_path)
        except OSError as exc:
            log(f"warning: cannot update reference cache: {exc}")
        return entries, "http"
    except Exception as exc:  # noqa: BLE001
        log(f"warning: group reference fetch failed ({exc}); trying cache")
        try:
            with open(cache_path, "rb") as f:
                entries = parse_reference(f.read().decode("utf-8-sig"))
            return entries, "cache"
        except Exception as exc2:  # noqa: BLE001
            log(f"warning: no cached group reference ({exc2}); fallback to 未分组")
            return [], "none"


def norm_name(name: str) -> str:
    return re.sub(r"[\s\u3000\-_·（）()]+", "", name or "").lower()


def apply_grouping(channels: list[dict], ref_entries: list[dict[str, str]]) -> dict[str, int]:
    by_id: dict[str, dict[str, str]] = {}
    by_name: dict[str, dict[str, str]] = {}
    for e in ref_entries:
        if e.get("tvg-id"):
            by_id.setdefault(e["tvg-id"], e)
        if e.get("tvg-name"):
            by_name.setdefault(norm_name(e["tvg-name"]), e)

    matched = 0
    for idx, ch in enumerate(channels):
        ref = by_id.get(ch["id"]) or by_name.get(norm_name(ch["name"]))
        if ref:
            matched += 1
            display = (ref.get("tvg-name") or "").strip() or ch["name"]
            group = (ref.get("group-title") or "").strip() or "未分组"
            chno = (ref.get("tvg-chno") or "").strip()
        else:
            display = ch["name"]
            group = "未分组"
            chno = ""
        ch["display_name"] = display
        ch["group"] = group
        ch["chno"] = chno
        ch["_idx"] = idx
    channels.sort(
        key=lambda c: (
            (0, int(c["chno"])) if c["chno"].isdigit() else (1, int(c["_idx"]))
        )
    )
    return {"matched": matched, "unmatched": len(channels) - matched}


def udp_url(ch: dict) -> str:
    igmp = ch["igmp"]
    if igmp.startswith("igmp://"):
        return f"{RTP2HTTPD_BASE}/udp/{igmp[len('igmp://'):]}"
    if igmp.startswith("udp://"):
        return f"{RTP2HTTPD_BASE}/udp/{igmp[len('udp://'):]}"
    return ""


def build_catchup_source(rtsp_url: str) -> str:
    rest = rtsp_url[len("rtsp://"):] if rtsp_url.lower().startswith("rtsp://") else rtsp_url
    sep = "&" if "?" in rest else "?"
    return (
        f"{RTP2HTTPD_BASE}/rtsp/{rest}{sep}"
        "playseek=${(bu+8)yyyyMMddHHmmss}-${(eu+8)yyyyMMddHHmmss}"
        "&r2h-seek-mode=range(UTC%2B8/3600)"
    )


def clean_display(name: str) -> str:
    return name.replace(",", "，").replace('"', "'")


def build_live_m3u(channels: list[dict]) -> str:
    lines = ["#EXTM3U"]
    for ch in channels:
        name = clean_display(ch["display_name"])
        group = clean_display(ch["group"])
        attrs = []
        if ch["chno"]:
            attrs.append(f'tvg-chno="{ch["chno"]}"')
        attrs.append(f'tvg-id="{ch["id"]}"')
        attrs.append(f'tvg-name="{name}"')
        attrs.append(f'group-title="{group}"')
        lines.append(f"#EXTINF:-1 {' '.join(attrs)},{name}")
        lines.extend(EXTVLCOPT_LINES)
        url = ch["rtsp"] or udp_url(ch)
        if not url:
            raise RuntimeError(f"channel without url: {ch['id']}")
        lines.append(url)
    return "\n".join(lines) + "\n"


def build_live_full_m3u(channels: list[dict]) -> str:
    lines = ["#EXTM3U"]
    for ch in channels:
        name = clean_display(ch["display_name"])
        group = clean_display(ch["group"])
        attrs = []
        if ch["chno"]:
            attrs.append(f'tvg-chno="{ch["chno"]}"')
        attrs.append(f'tvg-id="{ch["id"]}"')
        attrs.append(f'tvg-name="{name}"')
        attrs.append(f'group-title="{group}"')
        if ch["rtsp"]:
            src = build_catchup_source(ch["rtsp"]).replace('"', "%22")
            attrs.append('catchup="default"')
            attrs.append('catchup-days="1"')
            attrs.append(f'catchup-source="{src}"')
        lines.append(f"#EXTINF:-1 {' '.join(attrs)},{name}")
        lines.extend(EXTVLCOPT_LINES)
        url = udp_url(ch)
        if not url:
            if ch["rtsp"]:
                url = f"{RTP2HTTPD_BASE}/rtsp/{ch['rtsp'][len('rtsp://'):]}"
            else:
                raise RuntimeError(f"channel without multicast url: {ch['id']}")
        lines.append(url)
    return "\n".join(lines) + "\n"


def validate_m3u(text: str, expect_total: int, expect_rtsp: int, expect_catchup: int) -> dict[str, int]:
    lines = text.splitlines()
    extinf = [l for l in lines if l.startswith("#EXTINF")]
    urls = [l for l in lines if l and not l.startswith("#")]
    stats = {
        "total": len(extinf),
        "urls": len(urls),
        "rtsp": sum(1 for u in urls if u.lower().startswith("rtsp://")),
        "udp": sum(1 for u in urls if "/udp/" in u),
        "catchup": sum(1 for l in extinf if 'catchup-source="' in l),
    }
    if stats["total"] != expect_total or stats["urls"] != expect_total:
        raise RuntimeError(f"m3u count mismatch: {stats} expect={expect_total}")
    if stats["rtsp"] != expect_rtsp or stats["catchup"] != expect_catchup:
        raise RuntimeError(
            f"m3u rtsp/catchup mismatch: {stats} expect_rtsp={expect_rtsp} expect_catchup={expect_catchup}"
        )
    return stats


def write_atomic(name: str, data: bytes) -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    tmp = os.path.join(OUT_DIR, f".{name}.tmp.{os.getpid()}")
    with open(tmp, "wb") as f:
        f.write(data)
    os.chmod(tmp, 0o644)
    os.replace(tmp, os.path.join(OUT_DIR, name))


# --------------------------------------------------------------------------- #
# 刷新状态与调度
# --------------------------------------------------------------------------- #
REFRESH_LOCK = threading.Lock()
STATE_LOCK = threading.RLock()
SCHEDULER: dict[str, object] = {
    "last_ok": 0.0,
    "last_fail": 0.0,
    "last_ip": None,
    "last_day": None,
}
STATE: dict[str, object] = {
    "container_started_at": None,
    "running": False,
    "current_trigger": None,
    "current_started_at": None,
    "last_attempt": None,
    "last_full_success": None,
    "last_m3u_success": None,
    "last_epg_success": None,
    "next_run": None,
    "schedule": {
        "refresh_interval_seconds": REFRESH_INTERVAL,
        "retry_interval_seconds": RETRY_INTERVAL,
        "epg_min_channels": MIN_EPG_CHANNELS,
    },
}


def init_state() -> None:
    STATE["container_started_at"] = iso_from_ts(time.time())
    try:
        with open(STATUS_FILE, encoding="utf-8") as f:
            saved = json.load(f)
        for key in (
            "last_attempt",
            "last_full_success",
            "last_m3u_success",
            "last_epg_success",
        ):
            if key in saved:
                STATE[key] = saved[key]
        last_ok = ts_from_iso(STATE.get("last_full_success"))
        if last_ok:
            SCHEDULER["last_ok"] = last_ok
            SCHEDULER["last_day"] = datetime.fromtimestamp(last_ok, CST).date().isoformat()
            SCHEDULER["last_ip"] = (
                (STATE.get("last_attempt") or {}).get("br_ip")
                if isinstance(STATE.get("last_attempt"), dict)
                else None
            )
    except (OSError, ValueError, TypeError):
        pass
    with STATE_LOCK:
        STATE["running"] = False
        STATE["current_trigger"] = None
        STATE["current_started_at"] = None
        STATE["next_run"] = _next_run_iso()


def _next_run_iso() -> str | None:
    if STATE.get("running"):
        return None
    now = time.time()
    last_ok = float(SCHEDULER.get("last_ok") or 0.0)
    last_fail = float(SCHEDULER.get("last_fail") or 0.0)
    if last_fail and now - last_fail < RETRY_INTERVAL:
        return iso_from_ts(last_fail + RETRY_INTERVAL)
    if last_ok:
        return iso_from_ts(last_ok + REFRESH_INTERVAL)
    return iso_from_ts(now)


def save_state() -> None:
    with STATE_LOCK:
        snapshot = dict(STATE)
        snapshot["next_run"] = _next_run_iso()
        STATE["next_run"] = snapshot["next_run"]
    try:
        os.makedirs(os.path.dirname(STATUS_FILE) or ".", exist_ok=True)
        tmp = STATUS_FILE + f".tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snapshot, f, ensure_ascii=False, indent=2)
        os.replace(tmp, STATUS_FILE)
    except OSError:
        pass


def set_running(trigger: str) -> None:
    with STATE_LOCK:
        STATE["running"] = True
        STATE["current_trigger"] = trigger
        STATE["current_started_at"] = iso_from_ts(time.time())
        STATE["next_run"] = None
    save_state()


def output_status() -> dict[str, dict[str, object]]:
    result: dict[str, dict[str, object]] = {}
    for name in ("live.m3u", "live-full.m3u", "epg.xml"):
        path = os.path.join(OUT_DIR, name)
        try:
            st = os.stat(path)
            result[name] = {
                "exists": True,
                "modified_at": iso_from_ts(st.st_mtime),
                "size": st.st_size,
            }
        except OSError:
            result[name] = {"exists": False, "modified_at": None, "size": 0}
    return result


def status_snapshot() -> dict[str, object]:
    with STATE_LOCK:
        snapshot = dict(STATE)
        snapshot["next_run"] = _next_run_iso()
        snapshot["outputs"] = output_status()
        snapshot["now"] = iso_from_ts(time.time())
        return snapshot


# --------------------------------------------------------------------------- #
# 单次刷新
# --------------------------------------------------------------------------- #
def refresh_once(trigger: str = "scheduled") -> dict[str, object]:
    t0 = time.time()
    result: dict[str, object] = {
        "ok": False,
        "trigger": trigger,
        "started_at": iso_from_ts(t0),
        "finished_at": None,
        "duration_seconds": None,
        "error": None,
        "br_ip": None,
        "token_expires": None,
        "channels": 0,
        "day": None,
        "m3u_updated": False,
        "epg_updated": False,
        "epg_with_programmes": 0,
        "epg_failed_channels": 0,
        "epg_programmes": 0,
        "epg_size": 0,
    }
    try:
        conf = load_config()
        ip = read_br_ip()
        if not ip:
            raise RuntimeError("cannot determine br-iptv IPv4 via ssh")
        result["br_ip"] = ip
        log(f"br-iptv ip={ip}")

        session, token, token_expires, channels = epg_login(conf, ip)
        result["token_expires"] = token_expires or None
        result["channels"] = len(channels)
        n_rtsp = sum(1 for c in channels if c["rtsp"])
        log(
            f"epg auth ok: channels={len(channels)} timeshift={n_rtsp} "
            f"multicast_only={len(channels) - n_rtsp} token_expires={token_expires or 'unknown'}"
        )

        ref_entries, ref_src = fetch_reference()
        stats = apply_grouping(channels, ref_entries)
        log(
            f"group reference: source={ref_src} entries={len(ref_entries)} "
            f"matched={stats['matched']}/{len(channels)} unmatched={stats['unmatched']}"
        )

        today = datetime.now(CST).date().isoformat()
        result["day"] = today

        # live.m3u (GB18030)
        live_text = build_live_m3u(channels)
        live_stats = validate_m3u(live_text, len(channels), n_rtsp, 0)
        write_atomic("live.m3u", live_text.encode("gb18030", "replace"))
        log(f"published live.m3u: {live_stats}")

        # live-full.m3u (UTF-8)
        full_text = build_live_full_m3u(channels)
        full_stats = validate_m3u(full_text, len(channels), 0, n_rtsp)
        if full_stats["udp"] != len(channels):
            raise RuntimeError(f"live-full udp count mismatch: {full_stats}")
        write_atomic("live-full.m3u", full_text.encode("utf-8"))
        log(f"published live-full.m3u: {full_stats}")
        result["m3u_updated"] = True

        # epg.xml
        progs_by_id: dict[str, list[dict]] = {}
        ok = fail = 0
        total_progs = 0
        for ch in channels:
            try:
                progs = fetch_programmes(session, ch, today)
                if progs:
                    progs_by_id[ch["id"]] = progs
                    ok += 1
                    total_progs += len(progs)
                else:
                    fail += 1
                    if fail <= 5:
                        log(f"warn: empty programme list for {ch['id']} {ch['display_name']}")
            except Exception as exc:  # noqa: BLE001
                fail += 1
                if fail <= 5:
                    log(f"warn: programme fetch failed for {ch['id']} {ch['display_name']}: {exc}")
            time.sleep(EPG_DELAY)

        result["epg_with_programmes"] = ok
        result["epg_failed_channels"] = fail
        result["epg_programmes"] = total_progs
        if ok >= MIN_EPG_CHANNELS:
            xml = build_xmltv(channels, progs_by_id)
            write_atomic("epg.xml", xml)
            result["epg_updated"] = True
            result["epg_size"] = len(xml)
            log(f"published epg.xml: channels_with_epg={ok}/{len(channels)} programmes={total_progs} size={len(xml)}")
        else:
            reason = (
                f"EPG 节目单不足：仅 {ok}/{len(channels)} 个频道，"
                f"需要 >= {MIN_EPG_CHANNELS}；保留旧 epg.xml，稍后重试"
            )
            result["error"] = reason
            log(
                f"warning: epg.xml NOT updated (only {ok}/{len(channels)} channels have programmes, "
                f"need >= {MIN_EPG_CHANNELS}); previous epg.xml kept"
            )
        result["ok"] = bool(result["m3u_updated"] and result["epg_updated"])
        log(f"refresh done in {time.time() - t0:.1f}s")
    except Exception as exc:  # noqa: BLE001
        result["error"] = str(exc)
        log(f"ERROR: refresh failed after {time.time() - t0:.1f}s: {exc}")
    finally:
        t1 = time.time()
        result["finished_at"] = iso_from_ts(t1)
        result["duration_seconds"] = round(t1 - t0, 1)
    return result


def _record_result(result: dict[str, object]) -> None:
    finished_ts = time.time()
    ok = bool(result.get("ok"))
    with STATE_LOCK:
        STATE["running"] = False
        STATE["current_trigger"] = None
        STATE["current_started_at"] = None
        STATE["last_attempt"] = result
        if result.get("m3u_updated"):
            STATE["last_m3u_success"] = result.get("finished_at")
        if result.get("epg_updated"):
            STATE["last_epg_success"] = result.get("finished_at")
        if ok:
            STATE["last_full_success"] = result.get("finished_at")
            SCHEDULER["last_ok"] = finished_ts
            SCHEDULER["last_fail"] = 0.0
            SCHEDULER["last_day"] = result.get("day")
            if result.get("br_ip"):
                SCHEDULER["last_ip"] = result.get("br_ip")
    save_state()


def _run_refresh_locked(trigger: str) -> dict[str, object]:
    """调用前已持有 ``REFRESH_LOCK``，结束后释放。"""
    try:
        result = refresh_once(trigger)
        if not result.get("ok"):
            with STATE_LOCK:
                SCHEDULER["last_fail"] = time.time()
        _record_result(result)
        return result
    finally:
        REFRESH_LOCK.release()


def start_manual_refresh() -> bool:
    if not REFRESH_LOCK.acquire(blocking=False):
        return False
    set_running("manual")
    try:
        threading.Thread(
            target=_run_refresh_locked, args=("manual",), name="manual-refresh", daemon=True
        ).start()
    except Exception:
        REFRESH_LOCK.release()
        with STATE_LOCK:
            STATE["running"] = False
            STATE["current_trigger"] = None
        raise
    return True


# --------------------------------------------------------------------------- #
# 探针
# --------------------------------------------------------------------------- #
def run_probe(n: int) -> int:
    try:
        conf = load_config()
        ip = read_br_ip()
        print(f"PROBE ssh br-iptv ip: {ip}")
        if not ip:
            return 1
        session, token, exp, channels = epg_login(conf, ip)
        print(f"PROBE auth ok: channels={len(channels)} timeshift={sum(1 for c in channels if c['rtsp'])} exp={exp or 'unknown'}")
        ref, src = fetch_reference()
        stats = apply_grouping(channels, ref)
        print(f"PROBE group reference: source={src} entries={len(ref)} matched={stats['matched']}/{len(channels)} unmatched={stats['unmatched']}")
        today = datetime.now(CST).date().isoformat()
        for ch in channels[:n]:
            print(f"PROBE channel: id={ch['id']} name={ch['name']} usernum={ch['usernum']} ref_name={ch['display_name']} group={ch['group']} chno={ch['chno']}")
            variants = [("epg", ch["name"])]
            if ch["display_name"] != ch["name"]:
                variants.append(("ref", ch["display_name"]))
            for label, cname in variants:
                try:
                    progs = fetch_programmes(session, ch, today, channelname=cname)
                    first = progs[0]["start"].strftime("%H:%M") if progs else "-"
                    last = progs[-1]["end"].strftime("%H:%M") if progs else "-"
                    print(f"PROBE programmes[{label}] {cname!r}: count={len(progs)} first={first} last={last}")
                except Exception as exc:  # noqa: BLE001
                    print(f"PROBE programmes[{label}] {cname!r}: ERROR {exc}")
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"PROBE FAILED: {exc}")
        return 1


# --------------------------------------------------------------------------- #
# 管理接口
# --------------------------------------------------------------------------- #
DASHBOARD_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>IPTV EPG 刷新管理</title>
<style>
  :root { color-scheme: dark; --bg:#0f141b; --card:#18202b; --line:#2b3645; --text:#e7edf5; --muted:#8fa0b5; --ok:#47c18b; --warn:#e4b04b; --bad:#e26868; --btn:#3478f6; }
  * { box-sizing: border-box; }
  body { margin:0; padding:20px; background:var(--bg); color:var(--text); font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif; }
  main { max-width:960px; margin:0 auto; display:grid; gap:14px; }
  header { display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap; }
  h1 { font-size:19px; margin:0; }
  button { background:var(--btn); color:#fff; border:0; border-radius:8px; padding:9px 16px; font-size:14px; cursor:pointer; }
  button:disabled { opacity:.55; cursor:not-allowed; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:14px; }
  .row { display:flex; justify-content:space-between; gap:12px; padding:5px 0; border-bottom:1px dashed rgba(255,255,255,.06); }
  .row:last-child { border-bottom:0; }
  .label { color:var(--muted); }
  .value { text-align:right; overflow-wrap:anywhere; font-variant-numeric:tabular-nums; }
  .ok { color:var(--ok); } .bad { color:var(--bad); } .warn { color:var(--warn); }
  pre { margin:0; padding:12px; border-radius:8px; background:#0b1017; border:1px solid var(--line); height:48vh; overflow:auto; white-space:pre-wrap; word-break:break-all; font:12px/1.55 ui-monospace,SFMono-Regular,Menlo,monospace; }
  h2 { font-size:14px; margin:0 0 10px; color:var(--muted); font-weight:600; }
</style>
</head>
<body>
<main>
  <header>
    <h1>IPTV EPG 刷新管理</h1>
    <button id="refreshBtn" type="button">立即刷新</button>
  </header>
  <section class="card" id="statusCard"><h2>状态</h2><div id="status"></div></section>
  <section class="card"><h2>最近更新日志</h2><pre id="logs">加载中…</pre></section>
</main>
<script>
const $ = (id) => document.getElementById(id);
let busy = false;
function row(label, value, cls) {
  const d = document.createElement('div'); d.className = 'row';
  const a = document.createElement('span'); a.className = 'label'; a.textContent = label;
  const b = document.createElement('span'); b.className = 'value' + (cls ? ' ' + cls : ''); b.textContent = value == null || value === '' ? '—' : String(value);
  d.append(a, b); return d;
}
async function loadStatus() {
  try {
    const r = await fetch('api/status', { cache: 'no-store' });
    const s = await r.json();
    busy = !!s.running;
    const btn = $('refreshBtn'); btn.disabled = busy;
    btn.textContent = busy ? '刷新中…' : '立即刷新';
    const card = $('status'); card.textContent = '';
    const last = s.last_attempt || {};
    const out = s.outputs || {};
    card.append(
      row('运行状态', busy ? '正在刷新（' + (s.current_trigger || '') + '）' : '空闲', busy ? 'warn' : 'ok'),
      row('上次结果', last.ok === true ? '成功' : (last.ok === false ? '失败/不完整' : '—'), last.ok === true ? 'ok' : (last.ok === false ? 'bad' : '')),
      row('上次触发', last.trigger),
      row('上次开始', last.started_at),
      row('上次结束', last.finished_at),
      row('耗时', last.duration_seconds != null ? last.duration_seconds + ' 秒' : null),
      row('上次错误', last.error, last.error ? 'bad' : ''),
      row('EPG 成功时间', s.last_epg_success),
      row('M3U 成功时间', s.last_m3u_success),
      row('下一轮计划', s.next_run),
      row('epg.xml 更新时间', out['epg.xml'] && out['epg.xml'].modified_at),
      row('live-full.m3u 更新时间', out['live-full.m3u'] && out['live-full.m3u'].modified_at),
      row('日志保留文件', '/app/cache/refresh.log')
    );
  } catch (e) {
    const card = $('status'); card.textContent = '';
    card.append(row('请求失败', String(e), 'bad'));
  }
}
async function loadLogs() {
  try {
    const r = await fetch('api/logs?lines=300&format=text', { cache: 'no-store' });
    $('logs').textContent = await r.text() || '暂无日志';
    const el = $('logs'); el.scrollTop = el.scrollHeight;
  } catch (e) { $('logs').textContent = '读取日志失败：' + e; }
}
$('refreshBtn').addEventListener('click', async () => {
  if (busy) return;
  const btn = $('refreshBtn'); btn.disabled = true; btn.textContent = '提交中…';
  try {
    const r = await fetch('api/refresh', { method: 'POST' });
    const data = await r.json();
    if (!r.ok) alert(data.detail || data.message || '无法开始刷新');
  } catch (e) { alert('请求失败：' + e); }
  await loadStatus(); await loadLogs();
});
loadStatus(); loadLogs();
setInterval(() => { loadStatus(); loadLogs(); }, 3000);
</script>
</body>
</html>
"""


class AdminHandler(BaseHTTPRequestHandler):
    server_version = "iptv-epg-admin/1.0"

    def log_message(self, fmt: str, *args: object) -> None:  # noqa: A003
        # 健康检查等高频访问不写入刷新日志
        pass

    def _send(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, code: int, payload: object) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8")

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        if path == "/":
            self._send(200, DASHBOARD_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/api/health":
            self._json(200, {"ok": True})
            return
        if path == "/api/status":
            self._json(200, status_snapshot())
            return
        if path == "/api/logs":
            try:
                lines = int((query.get("lines") or ["200"])[0])
            except ValueError:
                lines = 200
            items = get_logs(lines)
            if (query.get("format") or [""])[0] == "text":
                self._send(200, ("\n".join(items) + "\n").encode("utf-8"), "text/plain; charset=utf-8")
            else:
                self._json(200, {"lines": items, "count": len(items)})
            return
        if path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
            return
        self._json(404, {"ok": False, "detail": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/api/refresh":
            self._json(404, {"ok": False, "detail": "not found"})
            return
        if start_manual_refresh():
            self._json(202, {"ok": True, "accepted": True, "detail": "已开始刷新"})
        else:
            self._json(409, {"ok": False, "detail": "已有刷新任务正在运行，请稍后再试"})


def start_admin_server() -> ThreadingHTTPServer | None:
    try:
        server = ThreadingHTTPServer((ADMIN_LISTEN, ADMIN_PORT), AdminHandler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, name="admin-http", daemon=True).start()
        log(f"admin server listening on {ADMIN_LISTEN}:{ADMIN_PORT}")
        return server
    except OSError as exc:
        log(f"ERROR: admin server failed to listen on {ADMIN_LISTEN}:{ADMIN_PORT}: {exc}")
        return None


# --------------------------------------------------------------------------- #
# 主循环
# --------------------------------------------------------------------------- #
def main_loop() -> None:
    last_ip_check = 0.0
    log("iptv-epg started (loop mode)")
    while True:
        try:
            now = time.time()
            today = datetime.now(CST).date().isoformat()
            due = False
            last_ok = float(SCHEDULER.get("last_ok") or 0.0)
            last_fail = float(SCHEDULER.get("last_fail") or 0.0)
            last_day = SCHEDULER.get("last_day")
            last_ip = SCHEDULER.get("last_ip")
            if last_fail and last_fail > last_ok:
                # 上次未完整成功（含仅 M3U 成功但 EPG 未更新），按重试间隔继续尝试
                due = True
            elif last_ok == 0.0:
                due = True
            elif now - last_ok >= REFRESH_INTERVAL:
                due = True
            elif last_day and today != last_day:
                due = True
            elif now - last_ip_check >= IP_CHECK_INTERVAL:
                last_ip_check = now
                ip = read_br_ip()
                if ip:
                    if last_ip and ip != last_ip:
                        log(f"br-iptv ip changed: {last_ip} -> {ip}")
                        due = True
                    elif not last_ip:
                        due = True

            if due:
                if last_fail and now - last_fail < RETRY_INTERVAL:
                    time.sleep(10)
                    continue
                if not REFRESH_LOCK.acquire(blocking=False):
                    # 手动刷新正在执行；稍后再检查
                    time.sleep(2)
                    continue
                set_running("scheduled")
                result = _run_refresh_locked("scheduled")
                if result.get("ok"):
                    log("refresh scheduled ok; sleeping until next interval")
                else:
                    log(f"refresh incomplete; retry in {RETRY_INTERVAL}s")
                sleep_for = 3
            else:
                sleep_for = 15
        except Exception as exc:  # noqa: BLE001
            log(f"loop error: {exc}")
        time.sleep(sleep_for)


def main() -> int:
    args = sys.argv[1:]
    if "--once" in args:
        _load_log_tail()
        result = refresh_once("cli")
        return 0 if result.get("ok") else 1
    if "--probe" in args:
        n = 2
        idx = args.index("--probe")
        if idx + 1 < len(args) and args[idx + 1].isdigit():
            n = int(args[idx + 1])
        return run_probe(n)
    _load_log_tail()
    init_state()
    start_admin_server()
    main_loop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
