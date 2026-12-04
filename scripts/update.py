#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自用影视仓 / TVBox 配置聚合器（零依赖，Python 3.8+）。

用法：
    python scripts/update.py

流程：
    config/sources.json -> 逐个源按顺序试地址（单仓 / 多仓都支持）
    -> 展开多仓 -> 过滤公告推广站 -> 写出 output/ 下的文件

设计原则：
    1. 多仓里的地址一律指向上游原地址，你自己的仓库只托管「索引」这一个文件，
       所以哪怕哪天换托管、换域名，App 里也只需要改一个地址。
    2. 任何一个源挂了都不影响整体；全部挂了就保留上一次的结果，绝不刷空。
    3. 只用标准库，不需要 pip install，Actions 里几十秒跑完。
"""

import gzip
import json
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from itertools import zip_longest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CFG = ROOT / "config"
OUT = ROOT / "output"

USER_AGENT = "okhttp/3.12.0"
TIMEOUT = 15
RETRIES = 2
WORKERS = 6

FILTER_DEFAULTS = {
    "block_api": ["csp_notice", "csp_config", "csp_push", "csp_market"],
    "block_name_keywords": ["公告", "推送", "公众号", "加群", "广告", "赞助", "收费", "贩卖", "购买", "推广", "福利", "引流", "关注"],
    "extra_ads": [],
    "max_sites": 400,
    "max_multi_entries": 150,
}

_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://")


# ---------------------------------------------------------------- HTTP

def to_ascii_url(url):
    """把中文域名 / 中文路径转成可请求的 ASCII URL（否则 Actions 里直接报错）。"""
    url = (url or "").strip()
    if not url:
        return ""
    if not _SCHEME_RE.match(url):
        url = "http://" + url
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        try:
            host = host.encode("idna").decode("ascii")
        except Exception:
            pass
        netloc = host
        try:
            port = parts.port
        except ValueError:
            port = None
        if port:
            netloc = host + ":" + str(port)
        path = urllib.parse.quote(parts.path, safe="/%:@!$&'()*+,;=-._~")
        query = urllib.parse.quote(parts.query, safe="=&%:@!$'()*+,;/?-._~")
        return urllib.parse.urlunsplit((parts.scheme, netloc, path, query, ""))
    except Exception:
        return url


def _is_http(url):
    return bool(re.match(r"^https?://", url or "", re.I))


def absolute_url(base, ref):
    """把 ./jar/x.jar 这类相对路径按「所在配置的地址」补成绝对地址。

    这里不用 urljoin：它会顺手把 https:// 规整成 https:/，把 gh-proxy 这类
    「前缀套完整 URL」的加速地址弄坏，所以用手工拼接。
    """
    ref = (ref or "").strip()
    if not ref:
        return ""
    if _SCHEME_RE.match(ref):
        return ref
    if ref.startswith("//"):
        return "https:" + ref
    base = base.split("#")[0].split("?")[0]
    if ref.startswith("/"):
        m = re.match(r"^(https?://[^/]+)", base)
        return (m.group(1) if m else base) + ref
    if not base.endswith("/"):
        cut = base.rfind("/")
        base = base[: cut + 1] if cut > 8 else base + "/"
    while ref.startswith("./"):
        ref = ref[2:]
    return base + ref


def decode_bytes(raw):
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _get_once(url, insecure=False):
    req = urllib.request.Request(
        to_ascii_url(url),
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "Accept-Encoding": "gzip, deflate",
            "Connection": "close",
        },
    )
    kwargs = {"timeout": TIMEOUT}
    if insecure:
        kwargs["context"] = ssl._create_unverified_context()
    with urllib.request.urlopen(req, **kwargs) as resp:
        raw = resp.read()
        enc = (resp.headers.get("Content-Encoding") or "").lower()
    if enc == "gzip":
        raw = gzip.decompress(raw)
    elif enc == "deflate":
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            raw = zlib.decompress(raw, -zlib.MAX_WBITS)
    return decode_bytes(raw)


def _is_cert_error(exc):
    reason = getattr(exc, "reason", None)
    if isinstance(reason, ssl.SSLError):
        return True
    text = str(reason or exc)
    return "CERTIFICATE_VERIFY_FAILED" in text or "certificate verify failed" in text


def http_get(url):
    last = None
    for attempt in range(RETRIES + 1):
        try:
            return _get_once(url)
        except urllib.error.HTTPError as exc:
            last = exc
            # 404/410 这类确定性失败不用重试
            if 400 <= exc.code < 500 and exc.code not in (403, 408, 429):
                raise
            time.sleep(0.8 * (attempt + 1))
        except urllib.error.URLError as exc:
            last = exc
            if _is_cert_error(exc):
                # 部分国内站证书链不全，退回不校验再试一次
                try:
                    return _get_once(url, insecure=True)
                except Exception as exc2:
                    last = exc2
            else:
                time.sleep(0.8 * (attempt + 1))
        except ssl.SSLError as exc:
            last = exc
            try:
                return _get_once(url, insecure=True)
            except Exception as exc2:
                last = exc2
        except Exception as exc:
            last = exc
            time.sleep(0.8 * (attempt + 1))
    if last is not None:
        raise last
    raise RuntimeError("请求失败: " + url)


# ---------------------------------------------------------------- JSON

def _strip_comments(text):
    """去掉 JSON 里的 // 和 /* */ 注释，但不动字符串内部的斜杠（URL 里全是斜杠）。"""
    out = []
    i = 0
    n = len(text)
    in_str = False
    esc = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def loads_lenient(text):
    """很多接口会带注释、尾逗号、BOM、字符串里的裸换行，标准 json 直接炸，这里逐层兜底。"""
    text = (text or "").strip().lstrip("\ufeff")
    try:
        return json.loads(text)
    except Exception:
        pass
    cleaned = re.sub(r",(\s*[}\]])", r"\1", _strip_comments(text))
    try:
        # strict=False 允许字符串里出现未转义的控制字符
        return json.loads(cleaned, strict=False)
    except Exception:
        pass
    # 多个 JSON 首尾相接时，只取第一个完整对象
    obj, _ = json.JSONDecoder(strict=False).raw_decode(cleaned.lstrip())
    return obj


# ---------------------------------------------------------------- 处理

def clean_name(name):
    name = re.sub(r"\s+", " ", str(name or "")).strip(" ·-|")
    return name[:28] if name else "未命名"


def is_blocked(site, filters):
    api = str(site.get("api") or "").strip().lower()
    if api and api in (filters.get("block_api") or []):
        return True
    name = str(site.get("name") or "")
    for kw in filters.get("block_name_keywords") or []:
        if kw and kw in name:
            return True
    return False


def parse_entry(item):
    if isinstance(item, dict):
        url = str(item.get("url") or item.get("api") or "").strip()
        name = str(item.get("name") or item.get("title") or "").strip()
        return (clean_name(name) if name else "线路", url)
    if isinstance(item, str):
        return ("线路", item.strip())
    return ("线路", "")


def run_source(src, filters):
    res = {
        "id": str(src.get("id") or src.get("name") or "src"),
        "name": str(src.get("name") or src.get("id") or "源"),
        "ok": False,
        "kind": "-",
        "url": "",
        "sites": 0,
        "error": "",
        "entries": [],
        "cfg": None,
    }
    urls = src.get("urls") or ([src.get("url")] if src.get("url") else [])
    urls = [u for u in urls if u]
    if not urls:
        res["error"] = "没有配置 url"
        return res

    for url in urls:
        try:
            data = loads_lenient(http_get(url))
        except Exception as exc:
            res["error"] = "%s [%s]" % (exc, url)
            continue

        if not isinstance(data, dict):
            res["error"] = "顶层不是 JSON 对象 [%s]" % url
            continue

        multi = data.get("urls")
        if isinstance(multi, list) and multi:
            entries = []
            for item in multi:
                name, u = parse_entry(item)
                if u:
                    entries.append((res["name"] + "·" + name, u))
            if entries:
                res.update(ok=True, kind="多仓", url=url, entries=entries)
                return res
            res["error"] = "多仓是空的 [%s]" % url
            continue

        sites = data.get("sites")
        if isinstance(sites, list):
            res.update(ok=True, kind="单仓", url=url, sites=len(sites), cfg=data)
            res["entries"] = [(res["name"], url)]
            return res

        res["error"] = "缺少 sites / urls 字段 [%s]" % url

    return res


def merge_single(results, filters):
    """把所有单仓源的 sites 合并成一份；按源轮流取，避免排在前面的源把名额占满。"""
    cap = int(filters.get("max_sites") or 400)
    buckets = []
    parses = []
    lives = []
    ads = set(filters.get("extra_ads") or [])
    seen_parses = set()
    seen_lives = set()
    spider_weight = {}
    ijk = None

    for res in results:
        cfg = res.get("cfg")
        if not isinstance(cfg, dict):
            continue

        spider = absolute_url(res["url"], cfg.get("spider") or "")
        if not _is_http(spider):
            spider = ""
        if spider:
            spider_weight[spider] = spider_weight.get(spider, 0) + len(cfg.get("sites") or [])
        if ijk is None and isinstance(cfg.get("ijk"), list) and cfg["ijk"]:
            ijk = cfg["ijk"]

        bucket = []
        for site in cfg.get("sites") or []:
            if not isinstance(site, dict) or is_blocked(site, filters):
                continue
            site = dict(site)
            jar = absolute_url(res["url"], site.get("jar"))
            if jar:
                if not _is_http(jar):
                    continue  # 相对路径补不成绝对地址，远程配置必然用不了
                site["jar"] = jar
            elif spider:
                site["jar"] = spider  # 没有单独 jar 就继承源的 spider
            elif str(site.get("api") or "").lower().startswith("csp_"):
                continue  # 必须有 jar 才能跑的站点，没 jar 直接丢掉
            bucket.append((res["id"], site))
        if bucket:
            buckets.append(bucket)

        for p in cfg.get("parses") or []:
            if not isinstance(p, dict):
                continue
            sig = (str(p.get("name") or ""), str(p.get("url") or ""))
            if sig in seen_parses:
                continue
            seen_parses.add(sig)
            parses.append(p)

        for lv in cfg.get("lives") or []:
            if not isinstance(lv, dict):
                continue
            sig = (str(lv.get("name") or ""), str(lv.get("url") or ""))
            if sig in seen_lives:
                continue
            seen_lives.add(sig)
            lives.append(lv)

        for ad in cfg.get("ads") or []:
            if isinstance(ad, str) and ad.strip():
                ads.add(ad.strip())

    if not buckets:
        return None

    # 各源轮流取，雨露均沾，不会出现「前两个源把 400 个名额吃满」
    sites = []
    seen_keys = set()
    for row in zip_longest(*buckets):
        for item in row:
            if item is None:
                continue
            src_id, site = item
            key = str(site.get("key") or site.get("name") or "").strip()
            if not key:
                key = "site_%d" % len(sites)
            if key in seen_keys:
                key = "%s_%s" % (src_id, key)
            seen_keys.add(key)
            site["key"] = key
            sites.append(site)
            if len(sites) >= cap:
                break
        if len(sites) >= cap:
            break

    if not sites:
        return None

    spider = ""
    if spider_weight:
        spider = max(spider_weight, key=lambda k: spider_weight[k])
    out = {
        "spider": spider,
        "sites": sites,
        "parses": parses,
        "lives": lives,
        "ads": sorted(ads),
        "warningText": "",
    }
    if ijk:
        out["ijk"] = ijk
    return out


# ---------------------------------------------------------------- 输出

def write_json(path, obj):
    with path.open("w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(obj, ensure_ascii=False, indent=2))
        f.write("\n")


def update_readme(status):
    readme = ROOT / "README.md"
    if not readme.exists():
        return
    text = readme.read_text(encoding="utf-8")
    if "<!-- STATUS_START -->" not in text or "<!-- STATUS_END -->" not in text:
        return

    rows = ["| 源 | 状态 | 类型 | 地址 / 错误 |", "| --- | --- | --- | --- |"]
    for s in status["sources"]:
        if s["ok"]:
            flag = "✅"
        elif s.get("cached"):
            flag = "🟡 缓存"
        else:
            flag = "❌"
        detail = (s["url"] if s["ok"] else (s.get("error") or ""))[:80]
        detail = detail.replace("|", "/").replace("\n", " ")
        rows.append("| %s | %s | %s | `%s` |" % (s["name"], flag, s["kind"], detail))

    head = "> 最近更新：%s（北京时间） · 成功 **%d/%d** · 多仓 **%d** 条 · 单仓 **%d** 站\n\n" % (
        status["updated"], status["ok"], status["total"], status["entries"], status["sites"])
    block = "<!-- STATUS_START -->\n" + head + "\n".join(rows) + "\n<!-- STATUS_END -->"

    new_text = re.sub(r"<!-- STATUS_START -->.*?<!-- STATUS_END -->",
                      lambda m: block, text, count=1, flags=re.S)
    if new_text != text:
        with readme.open("w", encoding="utf-8", newline="\n") as f:
            f.write(new_text)


def load_cache():
    path = OUT / "cache.json"
    if not path.exists():
        return {}
    try:
        data = loads_lenient(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_cache(results):
    data = {
        "updated": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S"),
        "sources": {},
    }
    for res in results:
        if not res["entries"]:
            continue
        data["sources"][res["id"]] = {
            "name": res["name"],
            "entries": [[n, u] for n, u in res["entries"]],
        }
    write_json(OUT / "cache.json", data)


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    OUT.mkdir(parents=True, exist_ok=True)

    try:
        sources = loads_lenient((CFG / "sources.json").read_text(encoding="utf-8-sig"))
    except Exception as exc:
        print("sources.json 读不出来:", exc)
        return 1
    if isinstance(sources, dict):
        sources = sources.get("sources") or []
    if not sources:
        print("sources.json 里没有源")
        return 1

    filters = dict(FILTER_DEFAULTS)
    fpath = CFG / "filters.json"
    if fpath.exists():
        try:
            user_filters = loads_lenient(fpath.read_text(encoding="utf-8-sig"))
            if isinstance(user_filters, dict):
                filters.update(user_filters)
        except Exception as exc:
            print("filters.json 有问题，用默认值:", exc)

    print("开始更新，共 %d 个源" % len(sources))
    cache = load_cache()
    cached_sources = cache.get("sources")
    if not isinstance(cached_sources, dict):
        cached_sources = {}

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        results = list(pool.map(lambda s: run_source(s, filters), sources))

    # 这次没抓到（502/超时）的源，沿用上一次的条目，避免多仓列表忽多忽少
    for res in results:
        res["cached"] = False
        if res["ok"]:
            continue
        old = cached_sources.get(res["id"]) or {}
        pairs = []
        for item in old.get("entries") or []:
            if isinstance(item, (list, tuple)) and len(item) == 2 and item[1]:
                pairs.append((str(item[0]), str(item[1])))
        if pairs:
            res["entries"] = pairs
            res["cached"] = True

    for res in results:
        if res["ok"]:
            flag = "OK  "
        elif res["cached"]:
            flag = "CACH"
        else:
            flag = "FAIL"
        detail = res["url"] if res["ok"] else res["error"]
        print("[%s] %-10s %-4s %s" % (flag, res["name"], res["kind"], detail))

    entries = []
    seen = set()
    for res in results:
        for name, url in res["entries"]:
            url = (url or "").strip()
            if not url or url in seen:
                continue
            seen.add(url)
            entries.append({"name": clean_name(name), "url": url})
    entries = entries[: int(filters.get("max_multi_entries") or 150)]

    single = merge_single(results, filters)
    ok_count = sum(1 for r in results if r["ok"])

    status = {
        "updated": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S"),
        "ok": ok_count,
        "total": len(results),
        "entries": len(entries),
        "sites": len(single["sites"]) if single else 0,
        "sources": [
            {
                "id": r["id"], "name": r["name"], "ok": r["ok"], "cached": r["cached"],
                "kind": r["kind"], "url": r["url"], "sites": r["sites"], "error": r["error"],
            }
            for r in results
        ],
    }

    if entries:
        write_json(OUT / "multi.json", {"urls": entries})
        print("多仓订阅: %d 条 -> output/multi.json" % len(entries))
    else:
        print("!! 所有源都失败，保留上次的 multi.json")

    if single:
        write_json(OUT / "single.json", single)
        print("单仓聚合: %d 个站点 -> output/single.json" % len(single["sites"]))

    write_json(OUT / "status.json", status)
    save_cache(results)
    total = len(results)
    if ok_count == total:
        color = "brightgreen"
    elif ok_count == 0:
        color = "red"
    elif ok_count * 10 >= total * 7:
        color = "green"
    else:
        color = "orange"
    write_json(OUT / "shield.json", {
        "schemaVersion": 1,
        "label": "接口",
        "message": "%d/%d ok" % (ok_count, total),
        "color": color,
    })
    update_readme(status)

    return 0 if entries else 1


if __name__ == "__main__":
    sys.exit(main())
