#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
精选直播海外 FAST 自动刷新脚本 (refresh_live_plus_fast.py)
特性：
1. 复用 build_curated_live.py 的语种识别、垃圾过滤、规范化与优先级规则；
2. 无 SSH 依赖，直接从 9 个公开 FAST 上游并发拉取最新 M3U（适配 GitHub Actions）；
3. 严格保留国内、港澳台、新马华语与日本频道原样不动，仅刷新韩国频道与欧美 5 大 FAST 分类；
4. 熔断保护：上游拉取成功源 < 3 个时直接跳过；刷新后总频道数 < 1500 或缺分类时拒绝写入；
5. 新增频道仅从已配置分流的 FAST 域名中挑选并做并发流媒体头探针验证（上限 150 条），
   确认返回有效 #EXTM3U 后才追加；最后同步导出 live_plus.m3u。
"""

from __future__ import annotations

import ssl
import subprocess
import sys
import urllib.parse
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from build_curated_live import (  # noqa: E402
    FAST_SOURCES,
    TARGET_CATEGORIES,
    UA,
    candidate_priority_key,
    classify_target_category,
    detect_language_and_canonical,
    is_junk_channel,
    parse_m3u_entries,
)
from merge_live import LIVE_PLUS_FILE, LIVE_PLUS_M3U_FILE, export_m3u  # noqa: E402

FAST_REFRESH_CATEGORIES = {
    "韩国频道",
    "欧美新闻财经",
    "欧美电影剧集",
    "欧美纪录探索",
    "欧美体育",
    "欧美娱乐少儿音乐",
}

FAST_ROUTED_DOMAINS = (
    "jmp2.uk",
    "epg.provider.plex.tv",
    "live-content.xumo.com",
    "amagi.tv",
    "amdvids.com",
    "pluto.tv",
    "plutotv.net",
    "wurl.com",
    "ottera.tv",
    "delivery.roku.com",
    "frequency.stream",
    "nbcuni.com",
)

FAST_ALL_HOSTS = FAST_ROUTED_DOMAINS + ("cloudfront.net", "apsattv.com")

MAX_URLS_FAST = 3
MAX_NEW_PROBES = 150
MIN_REQUIRED_SOURCES = 3
MIN_TOTAL_CHANNELS = 1500


def _host_matches(url: str, suffixes: tuple[str, ...]) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return any(host == s or host.endswith("." + s) for s in suffixes)


def fetch_fast_no_ssh(src_name: str, url: str) -> str:
    timeout = "45" if "apsattv.com" in url else "15"
    cmd = ["curl", "-g", "-sS", "-L", "--connect-timeout", "8", "-m", timeout, "-A", UA, url]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode == 0 and "#EXTM3U" in proc.stdout[:400]:
        return proc.stdout
    raise RuntimeError(f"curl rc={proc.returncode}: {proc.stderr.strip()[:80]}")


def collect_fresh_fast_pools() -> tuple[int, dict[str, dict]]:
    """拉取 9 个 FAST 源并按规范化频道聚合排序。返回 (成功源数, canonical -> info)。"""
    succeeded = 0
    raw_items: list[dict] = []

    with ThreadPoolExecutor(max_workers=9) as ex:
        futs = {
            ex.submit(fetch_fast_no_ssh, name, url): (name, reg, grp)
            for name, url, reg, grp in FAST_SOURCES
        }
        for fut in as_completed(futs):
            src_name, def_reg, allowed_g = futs[fut]
            try:
                txt = fut.result()
                parsed = parse_m3u_entries(txt, src_name, def_reg, allowed_g)
                raw_items.extend(parsed)
                succeeded += 1
                print(f"  📥 {src_name:16s}: {len(parsed):4d} 条候选流")
            except Exception as e:
                print(f"  ⚠️ {src_name:16s} 拉取失败: {e}")

    pools: dict[str, dict] = OrderedDict()
    seen_urls: set[str] = set()
    for it in raw_items:
        junk, _ = is_junk_channel(it["name"], it["group"], it["url"])
        if junk:
            continue
        u = it["url"].strip()
        if u in seen_urls:
            continue
        seen_urls.add(u)

        lang, canonical = detect_language_and_canonical(
            it["name"], it["source"], it["src_cat"], it["region"]
        )
        cat = classify_target_category(
            lang, it["name"], canonical, it["src_cat"], it["group"], it["region"]
        )
        if cat not in FAST_REFRESH_CATEGORIES:
            continue

        if canonical not in pools:
            pools[canonical] = {
                "canonical": canonical,
                "display": it["name"],
                "category": cat,
                "candidates": [],
            }
        pools[canonical]["candidates"].append(it)

    for info in pools.values():
        info["candidates"].sort(key=candidate_priority_key)
        info["candidates"] = info["candidates"][:MAX_URLS_FAST]

    return succeeded, pools


def parse_live_plus(path: Path) -> OrderedDict[str, list[tuple[str, str]]]:
    """按原始分类与行顺序读取现有 live_plus.txt。"""
    cats: OrderedDict[str, list[tuple[str, str]]] = OrderedDict()
    cur_cat = ""
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#EXTM3U", "//")):
            continue
        if ",#genre#" in line.lower():
            cur_cat = line.split(",", 1)[0].strip()
            if cur_cat not in cats:
                cats[cur_cat] = []
            continue
        if "," not in line or not cur_cat:
            continue
        name, url = line.split(",", 1)
        name, url = name.strip(), url.strip()
        if name and url:
            cats[cur_cat].append((name, url))
    return cats


def probe_hls_manifest(url: str) -> bool:
    """快速验证新发现 FAST 链接是否返回有效 #EXTM3U。"""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=5, context=ctx) as resp:
            if resp.status != 200:
                return False
            chunk = resp.read(2048).decode("utf-8", errors="ignore")
            return "#EXTM3U" in chunk
    except Exception:
        return False


def main():
    if not LIVE_PLUS_FILE.exists():
        print(f"🚨 未找到 {LIVE_PLUS_FILE}，跳过 FAST 刷新。")
        return

    print("🚀 开始刷新 live_plus.txt 海外 FAST 频道...")
    succeeded, pools = collect_fresh_fast_pools()
    print(f"📊 FAST 上游成功 {succeeded}/{len(FAST_SOURCES)} 个，聚合出 {len(pools)} 个候选频道")

    if succeeded < MIN_REQUIRED_SOURCES or not pools:
        print(f"⚠️ 熔断保护：成功源数 ({succeeded}) 不足 {MIN_REQUIRED_SOURCES}，放弃本次覆写。")
        return

    cats = parse_live_plus(LIVE_PLUS_FILE)
    updated_cats: OrderedDict[str, list[tuple[str, str]]] = OrderedDict()
    seen_existing_canonicals: set[str] = set()
    refreshed_channels = 0
    replaced_urls = 0

    for cat, rows in cats.items():
        if cat not in FAST_REFRESH_CATEGORIES:
            updated_cats[cat] = rows
            continue

        # 在该分类内按 canonical 分组保留原有顺序
        grouped: OrderedDict[str, dict] = OrderedDict()
        for name, url in rows:
            reg = "kr" if cat == "韩国频道" else None
            _, canonical = detect_language_and_canonical(name, "live.txt", cat, reg)
            seen_existing_canonicals.add(canonical)
            if canonical not in grouped:
                grouped[canonical] = {"display": name, "urls": []}
            if url not in grouped[canonical]["urls"]:
                grouped[canonical]["urls"].append(url)

        out_rows: list[tuple[str, str]] = []
        for canonical, info in grouped.items():
            old_urls = info["urls"]
            if canonical in pools:
                fresh_urls = [c["url"] for c in pools[canonical]["candidates"]]
                kept_non_fast = [u for u in old_urls if not _host_matches(u, FAST_ALL_HOSTS)]
                merged: list[str] = []
                for u in fresh_urls + kept_non_fast:
                    if u not in merged:
                        merged.append(u)
                    if len(merged) >= MAX_URLS_FAST:
                        break
                if merged != old_urls:
                    refreshed_channels += 1
                    replaced_urls += len(merged)
                for u in merged:
                    out_rows.append((info["display"], u))
            else:
                for u in old_urls:
                    out_rows.append((info["display"], u))

        updated_cats[cat] = out_rows

    # 筛选有潜力的新频道（仅限已配置 OpenClash/Surfboard 分流的 FAST 域名）
    new_candidates: list[dict] = []
    for canonical, info in pools.items():
        if canonical in seen_existing_canonicals:
            continue
        routed_urls = [
            c["url"] for c in info["candidates"] if _host_matches(c["url"], FAST_ROUTED_DOMAINS)
        ]
        if routed_urls:
            new_candidates.append({
                "canonical": canonical,
                "display": info["display"],
                "category": info["category"],
                "url": routed_urls[0],
            })

    probe_batch = new_candidates[:MAX_NEW_PROBES]
    added_new = 0
    if probe_batch:
        print(f"🔍 发现 {len(new_candidates)} 个未收录 FAST 频道，测活前 {len(probe_batch)} 条...")
        with ThreadPoolExecutor(max_workers=20) as ex:
            futs = {ex.submit(probe_hls_manifest, it["url"]): it for it in probe_batch}
            for fut in as_completed(futs):
                it = futs[fut]
                try:
                    if fut.result():
                        updated_cats.setdefault(it["category"], []).append((it["display"], it["url"]))
                        added_new += 1
                except Exception:
                    pass

    # 安全断言检查，防止异常清空
    if len(updated_cats) < len(TARGET_CATEGORIES):
        raise RuntimeError(f"分类数量异常 ({len(updated_cats)} < {len(TARGET_CATEGORIES)})，放弃写入")

    total_rows = sum(len(v) for v in updated_cats.values())
    unique_names = len({(c, n) for c, rows in updated_cats.items() for n, _ in rows})
    if unique_names < MIN_TOTAL_CHANNELS:
        raise RuntimeError(f"频道总数过少 ({unique_names} < {MIN_TOTAL_CHANNELS})，放弃写入")

    out_lines: list[str] = []
    for cat, rows in updated_cats.items():
        if not rows:
            continue
        out_lines.append(f"{cat},#genre#")
        for name, url in rows:
            out_lines.append(f"{name},{url}")

    tmp = LIVE_PLUS_FILE.with_suffix(".txt.tmp")
    tmp.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    tmp.replace(LIVE_PLUS_FILE)

    export_m3u(LIVE_PLUS_FILE, LIVE_PLUS_M3U_FILE)
    print(
        f"✅ live_plus.txt FAST 刷新完成: 更新 {refreshed_channels} 个现有频道 ({replaced_urls} 条流)，"
        f"新增验证通过 {added_new} 个频道；总计 {unique_names} 个频道 / {total_rows} 条流。"
    )


if __name__ == "__main__":
    main()
