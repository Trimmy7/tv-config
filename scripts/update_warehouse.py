#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
TVBox / 影视仓 / FongMi 影视 多仓入口自动巡检、动态上游发现与永久固定镜像脚本 (update_warehouse.py)
特性：
1. 保留自建每日自动优选秒播源 (vod.json) 在首位（及 jsDelivr/GitHub 直连备用）；
2. 对容易更换域名的 5 个公用仓（饭太硬、肥猫、王二小、摸鱼儿、南风），除了内置主备域名外，
   每日自动从活跃 GitHub 聚合仓库抓取最新候选域名作为故障发现池，校验通过后原样镜像至
   mirrors/<file>，使客户端（Quest 3 / 电视）永远只需固定引用你的 GitHub 链接；
3. 对本身托管在 GitHub 且含大量 ./ 相对路径的 3 个仓（PG/OK综合、潇洒、香雅情），保持其 GitHub 固定路径并做镜像加速测活；
4. 严格校验明文 JSON / Base64(**) / AES-128-CBC 十六进制载荷（拦截 404 与 HTML 引流页），
   并在网络瞬断时通过本地已有镜像熔断保护，避免误删。
"""

import base64
import json
import re
import ssl
import subprocess
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WAREHOUSE_FILE = REPO_ROOT / "warehouse.json"
MIRRORS_DIR = REPO_ROOT / "mirrors"
MANIFEST_FILE = MIRRORS_DIR / "manifest.json"
TIMEOUT_SEC = 8.0

GHFAST_PREFIX = "https://ghfast.top/https://raw.githubusercontent.com/Trimmy7/tv-config/main/mirrors/"

DISCOVERY_FEEDS = [
    ("noimank", "json", "https://raw.githubusercontent.com/noimank/tvbox/main/tvboxmuti.json"),
    ("qingning", "md", "https://raw.githubusercontent.com/Zhou-Li-Bin/Tvbox-QingNing/main/README.md"),
]

# 已知失效/引流/非配置链接黑名单
BLOCKED_URL_SUBSTRINGS = (
    "肥猫.live",
    "xn--z7x900a.live",
    "yhqapp.com",
    "github.com/",  # 防止误抓仓库主页/issues，真正配置是 raw.githubusercontent.com
    "greasyfork.org",
    "profile-counter",
    "typing-svg",
    "shields.io",
)

# 候选多仓池
CANDIDATE_WAREHOUSES = [
    {
        "name": "⚡ 自建秒播源 (每日自动优选)",
        "endpoints": [
            "https://ghfast.top/https://raw.githubusercontent.com/Trimmy7/tv-config/main/vod.json",
        ],
        "always_keep": True,
    },
    {
        "name": "🍚 饭太硬线路",
        "mirror_file": "fty.txt",
        "discovery_keywords": ["饭太硬", "fty"],
        "endpoints": [
            "http://www.饭太硬.net/tv",
            "http://fty.888484.xyz/tv",
            "http://www.饭太硬.cc/tv",
        ],
        "always_keep": False,
    },
    {
        "name": "🐱 肥猫线路",
        "mirror_file": "feimao.txt",
        "discovery_keywords": ["肥猫", "fatcat"],
        "endpoints": [
            "http://肥猫.net/",
            "http://肥猫.net/tv",
            "http://hello.肥猫.net",
        ],
        "always_keep": False,
    },
    {
        "name": "🐮 王二小放牛娃",
        "mirror_file": "wex.json",
        "discovery_keywords": ["王二小", "wex", "放牛娃"],
        "endpoints": [
            "http://tvbox.王二小放牛娃.top",
            "https://9280.kstore.vip/newwex.json",
            "https://d.kstore.dev/download/9280/wex.json",
        ],
        "always_keep": False,
    },
    {
        "name": "🐟 摸鱼儿线路",
        "mirror_file": "fish.json",
        "discovery_keywords": ["摸鱼", "fish"],
        "endpoints": [
            "https://6800.kstore.vip/fish.json",
            "http://fish.y456y.com",
        ],
        "always_keep": False,
    },
    {
        "name": "🐼 PG/OK综合 (qist)",
        "endpoints": [
            "https://ghfast.top/https://raw.githubusercontent.com/qist/tvbox/master/jsm.json",
            "https://cdn.jsdelivr.net/gh/qist/tvbox@master/jsm.json",
            "https://raw.githubusercontent.com/qist/tvbox/master/jsm.json",
        ],
        "always_keep": False,
    },
    {
        "name": "😎 潇洒线路",
        "endpoints": [
            "https://ghfast.top/https://raw.githubusercontent.com/qist/tvbox/master/xiaosa/api.json",
            "https://qist.wyfc.qzz.io/xiaosa/api.json",
            "https://raw.githubusercontent.com/qist/tvbox/master/xiaosa/api.json",
        ],
        "always_keep": False,
    },
    {
        "name": "🍃 南风线路",
        "mirror_file": "nanfeng.txt",
        "discovery_keywords": ["南风", "yoursmile"],
        "endpoints": [
            "https://ghfast.top/https://raw.githubusercontent.com/yoursmile66/TVBox/main/XC.json",
            "https://cdn.jsdelivr.net/gh/yoursmile66/TVBox@main/XC.json",
            "https://raw.githubusercontent.com/yoursmile66/TVBox/main/XC.json",
        ],
        "always_keep": False,
    },
    {
        "name": "🌸 香雅情线路",
        "endpoints": [
            "https://ghfast.top/https://raw.githubusercontent.com/xyq254245/xyqonlinerule/main/XYQTVBox.json",
            "https://cdn.jsdelivr.net/gh/xyq254245/xyqonlinerule@main/XYQTVBox.json",
            "https://raw.githubusercontent.com/xyq254245/xyqonlinerule/main/XYQTVBox.json",
        ],
        "always_keep": False,
    },
    {
        "name": "⚡ 自建秒播源 (jsDelivr CDN备用)",
        "endpoints": [
            "https://cdn.jsdelivr.net/gh/Trimmy7/tv-config@main/vod.json",
        ],
        "always_keep": True,
    },
    {
        "name": "🌐 自建秒播源 (GitHub 直连)",
        "endpoints": [
            "https://raw.githubusercontent.com/Trimmy7/tv-config/main/vod.json",
        ],
        "always_keep": True,
    },
]


def to_ascii_url(url: str) -> str:
    """将含中文域名的 URL 转为 IDNA ASCII + 路径百分号编码，便于标准 HTTP 库请求。"""
    p = urllib.parse.urlsplit(url.strip())
    if not p.hostname:
        raise ValueError(f"Invalid URL: {url}")
    host = p.hostname.encode("idna").decode("ascii")
    netloc = f"{host}:{p.port}" if p.port else host
    path = urllib.parse.quote(p.path, safe="/:@!$&'()*+,;=-._~")
    query = urllib.parse.quote(p.query, safe="=&/:@!$'()*+,;=-._~?")
    return urllib.parse.urlunsplit((p.scheme, netloc, path, query, p.fragment))


def _is_valid_tvbox_text(txt: str) -> tuple[bool, int]:
    """判断明文是否为有效 TVBox 配置（包含 sites 且至少 3 个 key）。"""
    if not txt or txt.lstrip().startswith("<") or "<html" in txt[:400].lower():
        return False, 0
    if '"sites"' not in txt:
        return False, 0
    key_count = len(re.findall(r'"key"\s*:', txt))
    return key_count >= 3, key_count


def _try_decrypt_aes_hex(raw_hex: str) -> str | None:
    """解密 TVBox 标准十六进制 AES-128-CBC 载荷 (2423<key>2324<cipher><13B_iv>)。"""
    cleaned = re.sub(r"\s+", "", raw_hex)
    if "2423" not in cleaned or "2324" not in cleaned or len(cleaned) < 80:
        return None
    if not re.fullmatch(r"[0-9a-fA-F]+", cleaned):
        return None
    try:
        idx_start = cleaned.index("2423") + 4
        idx_end = cleaned.index("2324", idx_start)
        key_str = bytes.fromhex(cleaned[idx_start:idx_end]).decode("utf-8")
        iv_str = bytes.fromhex(cleaned[-26:]).decode("utf-8")
        cipher_bytes = bytes.fromhex(cleaned[idx_end + 4 : -26])
        key_hex = key_str.ljust(16, "0")[:16].encode("utf-8").hex()
        iv_hex = iv_str.ljust(16, "0")[:16].encode("utf-8").hex()
        proc = subprocess.run(
            ["openssl", "enc", "-aes-128-cbc", "-d", "-K", key_hex, "-iv", iv_hex],
            input=cipher_bytes,
            capture_output=True,
            timeout=5,
        )
        if proc.returncode == 0:
            return proc.stdout.decode("utf-8", errors="ignore")
    except Exception:
        return None
    return None


def validate_url(url: str) -> tuple[str, str, bytes]:
    """
    校验单个仓库链接状态。
    返回 (status, detail, raw_bytes):
      - VALID: 确认返回有效 TVBox 配置
      - HIJACK_OR_DEAD: 返回 HTML 引流页、404/410 或非 TVBox 无效响应
      - NET_ERROR: 超时、断连、TLS EOF 或 DNS 异常（可能是海外 CI 地域阻断）
    """
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    try:
        req = urllib.request.Request(
            to_ascii_url(url),
            headers={"User-Agent": "okhttp/3.15", "Accept": "*/*"},
        )
        with urllib.request.urlopen(req, timeout=TIMEOUT_SEC, context=ctx) as resp:
            if resp.status in (404, 410):
                return "HIJACK_OR_DEAD", f"HTTP {resp.status}", b""
            if resp.status != 200:
                return "NET_ERROR", f"HTTP {resp.status}", b""
            body = resp.read(2_500_000)
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            return "HIJACK_OR_DEAD", f"HTTP {e.code}", b""
        return "NET_ERROR", f"HTTP {e.code}", b""
    except Exception as e:
        return "NET_ERROR", str(e)[:80], b""

    txt = body.decode("utf-8", errors="ignore").strip()
    if txt.lstrip().startswith("<") or "<html" in txt[:400].lower() or "<!doctype" in txt[:200].lower():
        return "HIJACK_OR_DEAD", "HTML page returned", b""

    # 1. 明文 JSON
    ok, cnt = _is_valid_tvbox_text(txt)
    if ok:
        return "VALID", f"JSON sites~{cnt}", body

    # 2. Base64 (前缀带 **)
    if b"**" in body:
        idx = body.index(b"**")
        try:
            dec = base64.b64decode(body[idx + 2 :].strip()).decode("utf-8", errors="ignore")
            ok_b64, cnt_b64 = _is_valid_tvbox_text(dec)
            if ok_b64:
                return "VALID", f"Base64 sites~{cnt_b64}", body
        except Exception:
            pass

    # 3. TVBox AES-128-CBC Hex 加密
    dec_aes = _try_decrypt_aes_hex(txt)
    if dec_aes:
        ok_aes, cnt_aes = _is_valid_tvbox_text(dec_aes)
        if ok_aes:
            return "VALID", f"AES-CBC sites~{cnt_aes}", body

    return "HIJACK_OR_DEAD", f"Unrecognized payload ({len(body)} bytes)", b""


def _is_blocked_url(url: str) -> bool:
    u_low = url.lower()
    if not u_low.startswith(("http://", "https://")):
        return True
    if any(bad in u_low for bad in BLOCKED_URL_SUBSTRINGS):
        return True
    if u_low.endswith((".png", ".jpg", ".jpeg", ".gif", ".svg", ".apk", ".zip")):
        return True
    return False


def fetch_discovery_pairs() -> list[tuple[str, str]]:
    """从 GitHub 活跃聚合仓库抓取 (标签上下文, URL) 对，用于动态发现新域名。"""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    pairs: list[tuple[str, str]] = []

    for feed_name, kind, feed_url in DISCOVERY_FEEDS:
        try:
            req = urllib.request.Request(feed_url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=TIMEOUT_SEC, context=ctx) as resp:
                if resp.status != 200:
                    continue
                content = resp.read(1_000_000).decode("utf-8", errors="ignore")
            if kind == "json":
                data = json.loads(content)
                for item in data.get("urls", []):
                    if isinstance(item, dict) and item.get("url"):
                        pairs.append((str(item.get("name", "")), str(item["url"]).strip()))
            elif kind == "md":
                lines = content.splitlines()
                prev_label = ""
                for line in lines:
                    s = line.strip()
                    urls_in_line = re.findall(r'https?://[^\s<>"\'\)\]`]+', s)
                    if urls_in_line:
                        ctx_label = f"{prev_label} {s}"
                        for u in urls_in_line:
                            pairs.append((ctx_label, u.rstrip(".,;")))
                    if s and not s.startswith(("http://", "https://", "<img")):
                        prev_label = s
            print(f"🔎 上游发现源 [{feed_name}] 加载完成")
        except Exception as e:
            print(f"⚠️ 上游发现源 [{feed_name}] 加载失败（忽略）: {e}")

    return pairs


def discover_extra_endpoints(entry: dict, pairs: list[tuple[str, str]]) -> list[str]:
    """按关键字从发现池筛选该仓库的额外候选 URL，去重后追加到主备之后。"""
    keywords = [kw.lower() for kw in entry.get("discovery_keywords", [])]
    if not keywords:
        return list(entry["endpoints"])

    seen = set(entry["endpoints"])
    result = list(entry["endpoints"])
    for label, url in pairs:
        if url in seen or _is_blocked_url(url):
            continue
        combo = f"{label} {url}".lower()
        if any(kw in combo for kw in keywords):
            seen.add(url)
            result.append(url)
    return result


def load_existing_map() -> dict[str, str]:
    """读取现有 warehouse.json 中各名称对应的 URL，用于 CI 容错回退。"""
    if not WAREHOUSE_FILE.exists():
        return {}
    try:
        data = json.loads(WAREHOUSE_FILE.read_text(encoding="utf-8"))
        return {
            item["name"]: item["url"]
            for item in data.get("urls", [])
            if isinstance(item, dict) and "name" in item and "url" in item
        }
    except Exception:
        return {}


def write_bytes_atomic(target: Path, data: bytes):
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(target)


def resolve_warehouse_entry(
    entry: dict, existing_map: dict[str, str], discovery_pairs: list[tuple[str, str]]
) -> tuple[dict | None, dict | None]:
    """测活并更新静态镜像或筛选直连仓库。返回 (warehouse_item, manifest_item)。"""
    name = entry["name"]
    mirror_file = entry.get("mirror_file")
    candidates = discover_extra_endpoints(entry, discovery_pairs)

    if entry.get("always_keep"):
        chosen = candidates[0]
        status, detail, _ = validate_url(chosen)
        print(f"📌 [{name}] 自建源保留 -> {chosen} ({status}: {detail})")
        return {"name": name, "url": chosen}, None

    statuses = []
    for url in candidates:
        status, detail, raw_bytes = validate_url(url)
        statuses.append((url, status, detail))
        if status == "VALID":
            if mirror_file:
                mirror_path = MIRRORS_DIR / mirror_file
                write_bytes_atomic(mirror_path, raw_bytes)
                fixed_url = f"{GHFAST_PREFIX}{mirror_file}"
                print(f"✅ [{name}] 上游 {url} ({detail}) -> 已同步固定镜像 mirrors/{mirror_file}")
                manifest = {
                    "name": name,
                    "mirror_file": mirror_file,
                    "fixed_url": fixed_url,
                    "source_url": url,
                    "status": "UPDATED",
                    "detail": detail,
                    "bytes": len(raw_bytes),
                    "updated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
                return {"name": name, "url": fixed_url}, manifest
            else:
                print(f"✅ [{name}] 命中可用源 -> {url} ({detail})")
                return {"name": name, "url": url}, None

    # 未命中 VALID
    has_net_error = any(st == "NET_ERROR" for _, st, _ in statuses)
    summary = "; ".join(f"{u} => {st}({dt})" for u, st, dt in statuses[:5])

    if mirror_file:
        mirror_path = MIRRORS_DIR / mirror_file
        fixed_url = f"{GHFAST_PREFIX}{mirror_file}"
        if mirror_path.exists() and mirror_path.stat().st_size > 0:
            print(f"⚠️ [{name}] [MIRROR-KEEP] 本轮上游未命中，保留已有镜像 mirrors/{mirror_file} | {summary}")
            manifest = {
                "name": name,
                "mirror_file": mirror_file,
                "fixed_url": fixed_url,
                "source_url": None,
                "status": "KEPT_EXISTING",
                "detail": summary[:200],
                "bytes": mirror_path.stat().st_size,
                "updated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            return {"name": name, "url": fixed_url}, manifest

    if not has_net_error:
        print(f"💀 [{name}] 全部候选确认为死链或劫持页，已剔除！详情: {summary}")
        return None, None

    dead_urls = {u for u, st, _ in statuses if st == "HIJACK_OR_DEAD"}
    prev_url = existing_map.get(name)
    if prev_url and prev_url in candidates and prev_url not in dead_urls:
        fallback = prev_url
    else:
        non_dead = [u for u, st, _ in statuses if st != "HIJACK_OR_DEAD"]
        fallback = non_dead[0] if non_dead else candidates[0]

    print(f"⚠️ [{name}] [CI-FALLBACK] 全镜像网络异常，暂保留: {fallback} | 详情: {summary}")
    return {"name": name, "url": fallback}, None


def main():
    print(f"🚀 开始巡检多仓聚合配置与静态镜像 ({len(CANDIDATE_WAREHOUSES)} 个仓库)...")
    MIRRORS_DIR.mkdir(parents=True, exist_ok=True)
    existing_map = load_existing_map()
    discovery_pairs = fetch_discovery_pairs()

    with ThreadPoolExecutor(max_workers=6) as executor:
        results = list(
            executor.map(
                lambda e: resolve_warehouse_entry(e, existing_map, discovery_pairs),
                CANDIDATE_WAREHOUSES,
            )
        )

    final_urls = [item for item, _ in results if item is not None]
    manifests = [m for _, m in results if m is not None]

    if not final_urls:
        raise RuntimeError("所有多仓候选均失效，放弃覆写 warehouse.json")

    WAREHOUSE_FILE.write_text(
        json.dumps({"urls": final_urls}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    MANIFEST_FILE.write_text(
        json.dumps(
            {
                "updated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "mirrors": manifests,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"💾 成功更新 {WAREHOUSE_FILE.name}（{len(final_urls)} 条）及 {len(manifests)} 个静态镜像。")


if __name__ == "__main__":
    main()
