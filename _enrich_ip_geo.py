#!/usr/bin/env python3
"""Enrich known visitor IPs with offline geo cache via ip-api.com batch API.

Results are cached in data/ip_geo.json so the report never sends visitor IPs
to a third party on every page load. Only unknown IPs are looked up.

Usage:
    python _enrich_ip_geo.py           # fill missing IPs only
    python _enrich_ip_geo.py --test    # dry run, do not write cache
    python _enrich_ip_geo.py --refresh # re-query all IPs

Console output is ASCII-only (Windows GBK console).
"""
import ipaddress
import json
import os
import sys
import time
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_FILE = os.path.join(BASE_DIR, "data", "ip_geo.json")
LOG_FILES = [
    os.path.join(BASE_DIR, "data", "visitors_local.jsonl"),
    os.path.join(BASE_DIR, "data", "visitors.jsonl"),
]
BATCH_URL = "http://ip-api.com/batch?lang=zh-CN&fields=status,country,regionName,city,isp,query"
BATCH_SIZE = 100  # ip-api.com free tier limit


def normalize(entry: dict) -> dict:
    """Normalize geo naming, including China territory conventions."""
    country = (entry.get("country") or "").strip()
    region = (entry.get("regionName") or "").strip()
    city = (entry.get("city") or "").strip()
    # Normalize suffixes so Guangzhou / Shenzhen render consistently
    for suffix in ("市", "省"):
        if region.endswith(suffix):
            region = region[:-1]
        if city.endswith(suffix):
            city = city[:-1]
    if country in ("香港", "Hong Kong"):
        country = "中国香港"
        region = ""
        city = "香港"
    elif country in ("澳门", "Macao", "Macau"):
        country = "中国澳门"
        region = ""
        city = "澳门"
    elif country in ("台湾", "Taiwan"):
        country = "中国台湾"
    return {
        "country": country,
        "region": region,
        "city": city,
        "isp": (entry.get("isp") or "").strip(),
    }


def is_private(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip).is_private
    except ValueError:
        return False


def load_ips() -> list:
    ips = set()
    for path in LOG_FILES:
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ip = json.loads(line).get("ip", "")
                    except Exception:
                        continue
                    if not ip:
                        continue
                    try:
                        ipaddress.ip_address(ip)  # skip placeholders like "testclient"
                    except ValueError:
                        continue
                    if not is_private(ip):
                        ips.add(ip)
        except FileNotFoundError:
            pass
    return sorted(ips)


def load_cache() -> dict:
    try:
        with open(CACHE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def query_batch(ips: list) -> list:
    req = urllib.request.Request(
        BATCH_URL,
        data=json.dumps(ips).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=45) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> int:
    test_mode = "--test" in sys.argv
    refresh = "--refresh" in sys.argv
    cache = {} if refresh else load_cache()
    ips = load_ips()
    todo = ips if refresh else [ip for ip in ips if ip not in cache]
    print("TOTAL=%d CACHED=%d TODO=%d" % (len(ips), len(ips) - len(todo), len(todo)))
    if not todo:
        return 0
    if test_mode:
        print("[TEST] would query %d IPs" % len(todo))
        return 0

    ok = 0
    for i in range(0, len(todo), BATCH_SIZE):
        chunk = todo[i:i + BATCH_SIZE]
        try:
            results = query_batch(chunk)
        except Exception as e:
            print("ERROR: batch %d failed: %s" % (i // BATCH_SIZE + 1, e))
            return 1
        for item in results:
            if item.get("status") != "success":
                continue
            ip = item.get("query", "")
            if ip:
                cache[ip] = normalize(item)
                ok += 1
        if i + BATCH_SIZE < len(todo):
            time.sleep(1.5)  # stay below 45 req/min free tier

    os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")
    print("OK: resolved=%d cached_total=%d file=%s" % (ok, len(cache), CACHE_FILE))
    return 0


if __name__ == "__main__":
    sys.exit(main())
