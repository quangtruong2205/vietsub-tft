#!/usr/bin/env python3
"""Generate glossaries/tft_set<N>.yaml (champions, traits, items, augments) from datatft.com.

The site is a JS app; its game data lives in hashed static JSON files referenced by the
`loadData-*.js` chunk. This script follows index.html -> index-*.js -> loadData-*.js -> JSON.

    python scripts/tft_glossary.py              # newest set the site has
    python scripts/tft_glossary.py --season 18

Champion / trait / item / augment names map to the English names (VN server uses English
champion names). Chinese nicknames and Taiwan names are listed as aliases.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.request
from pathlib import Path

SITE = "https://www.datatft.com"
REPO_ROOT = Path(__file__).resolve().parent.parent
UA = {"User-Agent": "Mozilla/5.0 (vietsub glossary builder)"}


def _get(url: str) -> str:
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
        return r.read().decode("utf-8")


def _data_urls() -> dict[str, str]:
    """{season: absolute URL of the Chinese data JSON}."""
    html = _get(f"{SITE}/database")
    m = re.search(r'src="(/assets/index-[\w-]+\.js)"', html)
    if not m:
        raise SystemExit("index-*.js not found in page; site layout changed")
    index_js = _get(SITE + m.group(1))
    m = re.search(r"(loadData-[\w-]+\.js)", index_js)
    if not m:
        raise SystemExit("loadData-*.js not found; site layout changed")
    loader = _get(f"{SITE}/assets/{m.group(1)}")
    m = re.search(r"const m=\{(.*?)\}", loader)
    if not m:
        raise SystemExit("data URL map not found in loadData; site layout changed")
    return {k.strip('"'): f"{SITE}/assets/{f}"
            for k, f in re.findall(r'("?[\d.]+"?):new URL\("([^"]+)"', m.group(1))}


def _q(s: str) -> str:
    """YAML-safe scalar."""
    s = str(s).strip()
    if re.fullmatch(r"[\w一-鿿][\w一-鿿 .'&-]*", s) and s.lower() not in (
            "yes", "no", "on", "off", "true", "false", "null"):
        return s
    return json.dumps(s, ensure_ascii=False)


def _en(rec: dict) -> str:
    us = (rec.get("searchNames") or {}).get("US") or []
    return us[0] if us else ""


def _aliases(rec: dict, main: str) -> list[str]:
    names = list((rec.get("searchNames") or {}).get("CN") or [])
    names += rec.get("otherNames") or []
    names += (rec.get("searchNames") or {}).get("TW") or []
    if rec.get("title"):
        names.append(rec["title"])
    if rec.get("jccname"):
        names.append(rec["jccname"])
    seen, out = {main}, []
    for n in names:
        n = str(n).strip()
        if n and n not in seen and not re.fullmatch(r"[A-Za-z0-9 ]+", n):
            seen.add(n)
            out.append(n)
    return out


def build(season: str, data: dict) -> str:
    s = season.replace(".", "_")
    heroes, races, jobs = data[f"heros{s}"], data[f"races{s}"], data[f"jobs{s}"]
    equips, hexs = data.get(f"equips{s}", []), data.get(f"hexs{s}", [])
    trait_en = {t["name"]: _en(t) or t["name"] for t in races + jobs}

    out = [
        f"# TFT set {season}: tên Trung -> tên dùng trên server VN (tiếng Anh).",
        f"# Sinh tự động bởi scripts/tft_glossary.py từ {SITE}/database?season={season}. Đừng sửa tay;",
        "# thêm từ lóng/biệt danh vào glossaries/tft.yaml.",
        "# champions: 'tên: Tên EN  # giá | tộc hệ'; aliases: biệt danh / tên TW / danh hiệu -> tên EN.",
        "",
        "champions:",
    ]
    alias_lines: list[str] = []
    for h in sorted(heroes, key=lambda h: (h.get("price", 0), h["displayName"])):
        name, en = h["displayName"], _en(h) or h["displayName"]
        traits = ", ".join(trait_en.get(t, t) for t in (h.get("races") or []) + (h.get("jobs") or []))
        out.append(f"  {_q(name)}: {_q(en)}  # {h.get('price', '?')} vàng | {traits}")
        alias_lines += [f"  {_q(a)}: {_q(en)}" for a in _aliases(h, name)]

    out += ["", "champion_aliases:", *alias_lines, "", "traits:"]
    for t in races + jobs:
        out.append(f"  {_q(t['name'])}: {_q(_en(t) or t['name'])}")
        out += [f"  {_q(a)}: {_q(_en(t) or t['name'])}" for a in _aliases(t, t["name"])]

    out += ["", "items:"]
    for e in equips:
        en = _en(e)
        if not en or not e.get("name"):
            continue
        out.append(f"  {_q(e['name'])}: {_q(en)}")
        out += [f"  {_q(a)}: {_q(en)}" for a in _aliases(e, e["name"])]

    out += ["", "augments:"]
    seen: set[str] = set()
    for tier in hexs:
        for x in tier if isinstance(tier, list) else [tier]:
            en = _en(x)
            if not en or not x.get("name") or x["name"] in seen:
                continue
            seen.add(x["name"])
            out.append(f"  {_q(x['name'])}: {_q(en)}")
    return "\n".join(out) + "\n"


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--season", help="set number as the site names it (default: newest)")
    p.add_argument("--out", help="output path (default: glossaries/tft_set<season>.yaml)")
    a = p.parse_args()
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

    urls = _data_urls()
    season = a.season or max(urls, key=float)
    if season not in urls:
        raise SystemExit(f"Site has no data for set {season}. Available: {', '.join(sorted(urls, key=float))}")
    data = json.loads(_get(urls[season]))
    out = Path(a.out) if a.out else REPO_ROOT / "glossaries" / f"tft_set{season}.yaml"
    out.write_text(build(season, data), encoding="utf-8")
    s = season.replace(".", "_")
    print(f"OK set {season}: {len(data[f'heros{s}'])} champions, "
          f"{len(data[f'races{s}']) + len(data[f'jobs{s}'])} traits -> {out.relative_to(REPO_ROOT)}")


if __name__ == "__main__":
    main()
