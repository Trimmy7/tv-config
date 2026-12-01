#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
TVBox / 影视仓 / FongMi 影视 多仓入口自动巡检与故障切换脚本 (update_warehouse.py)
特性：
1. 保留自建每日自动优选秒播源 (vod.json) 在首位（及 jsDelivr/GitHub 直连备用）；
2. 并发测活主流公开单仓（饭太硬、肥猫、王二小、摸鱼儿、PG/OK综合、潇洒、南风、香雅情），
   支持明文 JSON、base64(**)、以及 TVBox AES-128-CBC 十六进制加密载荷校验；
3. 自动剔除 404 或 HTML 引流劫持页，并按镜像优先级自动故障切换；
4. CI 容错保护：若某仓库因海外 GitHub Actions 网络超时/风控无法连通（而非明确死链/劫持），
   保留当前 warehouse.json 中已有可用链接或主选链接，避免在海外 CI 环境误删国内线路。
"""

import base64
import json
import re
import ssl
import subprocess
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WAREHOUSE_FILE = REPO_ROOT / "warehouse.json"
TIMEOUT_SEC = 8.0

# 候选多仓池：每组按优先级排列，always_keep=True 表示自建源始终保留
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
        "endpoints": [
            "http://www.饭太硬.net/tv",
            "http://fty.888484.xyz/tv",
            "http://www.饭太硬.cc/tv",
        ],
        "always_keep": False,
    },
    {
        "name": "🐱 肥猫线路",
        "endpoints": [
            "http://肥猫.net/",
            "http://肥猫.net/tv",
            "http://hello.肥猫.net",
        ],
        "always_keep": False,
    },
    {
        "name": "🐮 王二小放牛娃",
        "endpoints": [
            "http://tvbox.王二小放牛娃.top",
            "https://9280.kstore.vip/newwex.json",
            "https://d.kstore.dev/download/9280/wex.json",
        ],
        "always_keep": False,
    },
    {
        "name": "🐟 摸鱼儿线路",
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
    p = urllib.parse.urlsplit(url)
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


def validate_url(url: str) -> tuple[str, str]:
    """
    校验单个仓库链接状态。
    返回 (status, detail):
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
                return "HIJACK_OR_DEAD", f"HTTP {resp.status}"
            if resp.status != 200:
                return "NET_ERROR", f"HTTP {resp.status}"
            body = resp.read(2_000_000)
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            return "HIJACK_OR_DEAD", f"HTTP {e.code}"
        return "NET_ERROR", f"HTTP {e.code}"
    except Exception as e:
        return "NET_ERROR", str(e)[:80]

    txt = body.decode("utf-8", errors="ignore").strip()
    if txt.lstrip().startswith("<") or "<html" in txt[:400].lower() or "<!doctype" in txt[:200].lower():
        return "HIJACK_OR_DEAD", "HTML page returned"

    # 1. 明文 JSON
    ok, cnt = _is_valid_tvbox_text(txt)
    if ok:
        return "VALID", f"JSON sites~{cnt}"

    # 2. Base64 (前缀带 **)
    if b"**" in body:
        idx = body.index(b"**")
        try:
            dec = base64.b64decode(body[idx + 2 :].strip()).decode("utf-8", errors="ignore")
            ok_b64, cnt_b64 = _is_valid_tvbox_text(dec)
            if ok_b64:
                return "VALID", f"Base64 sites~{cnt_b64}"
        except Exception:
            pass

    # 3. TVBox AES-128-CBC Hex 加密
    dec_aes = _try_decrypt_aes_hex(txt)
    if dec_aes:
        ok_aes, cnt_aes = _is_valid_tvbox_text(dec_aes)
        if ok_aes:
            return "VALID", f"AES-CBC sites~{cnt_aes}"

    return "HIJACK_OR_DEAD", f"Unrecognized payload ({len(body)} bytes)"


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


def resolve_warehouse_entry(entry: dict, existing_map: dict[str, str]) -> dict | None:
    """按镜像优先级测活单个仓库配置，并执行故障切换或 CI 容错保护。"""
    name = entry["name"]
    endpoints = entry["endpoints"]

    if entry.get("always_keep"):
        chosen = endpoints[0]
        status, detail = validate_url(chosen)
        print(f"📌 [{name}] 自建源保留 -> {chosen} ({status}: {detail})")
        return {"name": name, "url": chosen}

    statuses = []
    for url in endpoints:
        status, detail = validate_url(url)
        statuses.append((url, status, detail))
        if status == "VALID":
            print(f"✅ [{name}] 命中可用源 -> {url} ({detail})")
            return {"name": name, "url": url}

    # 所有镜像均未通过 VALID
    has_net_error = any(st == "NET_ERROR" for _, st, _ in statuses)
    summary = "; ".join(f"{u} => {st}({dt})" for u, st, dt in statuses)

    if not has_net_error:
        print(f"💀 [{name}] 全部镜像确认为死链或劫持页，已剔除！详情: {summary}")
        return None

    # 存在网络错误（如海外 CI 连国内站超时）：优先沿用现有非死链配置，否则用主镜像
    dead_urls = {u for u, st, _ in statuses if st == "HIJACK_OR_DEAD"}
    prev_url = existing_map.get(name)
    if prev_url and prev_url in endpoints and prev_url not in dead_urls:
        fallback = prev_url
    else:
        non_dead = [u for u, st, _ in statuses if st != "HIJACK_OR_DEAD"]
        fallback = non_dead[0] if non_dead else endpoints[0]

    print(f"⚠️ [{name}] [CI-FALLBACK] 全镜像网络异常，暂保留: {fallback} | 详情: {summary}")
    return {"name": name, "url": fallback}


def main():
    print(f"🚀 开始巡检多仓聚合配置 ({len(CANDIDATE_WAREHOUSES)} 个仓库)...")
    existing_map = load_existing_map()

    with ThreadPoolExecutor(max_workers=6) as executor:
        resolved = list(
            executor.map(lambda e: resolve_warehouse_entry(e, existing_map), CANDIDATE_WAREHOUSES)
        )

    final_urls = [item for item in resolved if item is not None]
    if not final_urls:
        raise RuntimeError("所有多仓候选均失效，放弃覆写 warehouse.json")

    payload = {"urls": final_urls}
    WAREHOUSE_FILE.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"💾 成功更新 {WAREHOUSE_FILE.name}，共 {len(final_urls)} 条仓库线路。")


if __name__ == "__main__":
    main()
