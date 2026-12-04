#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""穷尽检索：把主题下所有可检索条目收进候选池，并锁定快照保证可复现。

与 search_all.py 的分工：
- search_all.py 取「够用的前 N 条」，用于快速起量；
- harvest.py 翻页抓到 API 给不出新条目为止，全集写进候选池，
  索引表据此登记每一条；实际下载仍由 acquire.py --top 控制。

可复现：每次检索把 query / 时间窗 / 各源命中数 / 条目键摘要写进
00_索引/检索快照.json。默认 --reuse，快照存在就直接复用候选池，
不同人调用拿到的是同一份集合；要更新才显式 --refresh。
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import sys
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _common import (  # noqa: E402
    DIR_CACHE,
    DIR_INDEX,
    ensure_tree,
    find_root,
    http_json,
    load_json,
    norm_doi,
    now_str,
    print_table,
    record_key,
    save_json,
    setup_stdout,
)
from search_all import (  # noqa: E402
    DISPATCH,
    MATERIAL_SOURCES,
    PAPER_SOURCES,
    merge,
    score_records,
)

SNAPSHOT = "检索快照.json"
POOL_JSON = "候选池.json"
POOL_CSV = "候选池.csv"

# 每个源翻页时一页取多少条（多数 API 的上限）
PAGE_SIZE = {
    "openalex": 200,
    "crossref": 100,
    "arxiv": 100,
    "europepmc": 100,
    "doaj": 100,
    "plos": 100,
    "semantic": 100,
    "datacite": 100,
    "zenodo": 100,
    "figshare": 100,
}


def probe_total(src: str, query: str, from_date: str, mailto: str = "") -> int | None:
    """尽力拿到该源对这条检索式的命中总数；拿不到返回 None，不猜。"""
    try:
        if src == "openalex":
            p = {"search": query, "per-page": "1"}
            if from_date:
                p["filter"] = f"from_publication_date:{from_date}"
            if mailto:
                p["mailto"] = mailto
            key = os.environ.get("OPENALEX_API_KEY", "").strip()
            if key:
                p["api_key"] = key
            d = http_json("https://api.openalex.org/works?" + urllib.parse.urlencode(p), timeout=30)
            return int(((d or {}).get("meta") or {}).get("count"))
        if src == "crossref":
            # Crossref 的 total-results 对任何检索式都是百万级（近似全库），
            # 不反映真实命中数，宁可返回 None 也不编一个分母。
            return None
        if src == "europepmc":
            p = {"query": query, "format": "json", "pageSize": "1"}
            d = http_json(
                "https://www.ebi.ac.uk/europepmc/webservices/rest/search?" + urllib.parse.urlencode(p),
                timeout=30,
            )
            return int((d or {}).get("hitCount"))
        if src == "doaj":
            url = "https://doaj.org/api/search/articles/" + urllib.parse.quote(query) + "?pageSize=1"
            d = http_json(url, timeout=30)
            return int((d or {}).get("total"))
        if src == "plos":
            p = {"q": query, "rows": "0", "wt": "json"}
            d = http_json("https://api.plos.org/search?" + urllib.parse.urlencode(p), timeout=30)
            return int(((d or {}).get("response") or {}).get("numFound"))
        if src == "semantic":
            p = {"query": query, "limit": "1", "fields": "title"}
            d = http_json("https://api.semanticscholar.org/graph/v1/paper/search?" + urllib.parse.urlencode(p), timeout=30)
            return int((d or {}).get("total"))
        if src == "datacite":
            p = {"query": query, "page[size]": "1"}
            d = http_json("https://api.datacite.org/dois?" + urllib.parse.urlencode(p), timeout=30)
            return int(((d or {}).get("meta") or {}).get("total"))
        if src == "zenodo":
            p = {"q": query, "size": "1"}
            d = http_json("https://zenodo.org/api/records?" + urllib.parse.urlencode(p), timeout=30)
            return int(((d or {}).get("hits") or {}).get("total"))
    except Exception:
        return None
    return None


def call_source(src, query, page_size, from_date, offset, mailto, kind):
    fn = DISPATCH[src]
    kw = {"offset": offset}
    if src in ("openalex", "crossref"):
        kw["mailto"] = mailto
    if src == "openalex":
        kw["material"] = (kind != "paper")
    if src == "crossref":
        # 穷尽检索按标题匹配：模糊 query 会把上百万条不相关记录算进分母
        kw["field"] = "query.title"
    try:
        return fn(query, page_size, from_date, **kw)
    except TypeError:
        kw.pop("mailto", None)
        kw.pop("material", None)
        kw.pop("field", None)
        return fn(query, page_size, from_date, **kw)


def harvest(queries, sources, from_date, mailto, kind, max_pages, max_per_source):
    """逐源翻页。到 API 给不出新条目、翻页上限、或条数上限时停。

    停在哪一步要如实记进快照：capped 表示「还有但没抓」，不是「已经抓完」。
    """
    raw, stats = [], {}
    for src in sources:
        if src not in DISPATCH:
            stats[src] = {"status": "未知源", "fetched": 0, "pages": 0,
                          "total": None, "capped": False, "coverage": 0.0}
            continue
        ps = PAGE_SIZE.get(src, 100)
        total = 0
        has_total = False
        for q in queries:
            t = probe_total(src, q, from_date, mailto)
            if t is not None:
                total += t
                has_total = True
        total = total if has_total else None

        fetched, pages, status, capped = 0, 0, "ok", False
        offset = 0
        while pages < max_pages:
            page_items = 0
            failed = False
            for q in queries:
                try:
                    items = call_source(src, q, ps, from_date, offset, mailto, kind)
                except Exception as exc:
                    status = f"FAIL {exc}"[:120]
                    failed = True
                    items = []
                page_items += len(items)
                raw.extend(items)
            fetched += page_items
            pages += 1
            if page_items == 0:
                if failed and status.startswith("FAIL"):
                    pass
                break
            if max_per_source and fetched >= max_per_source:
                capped = True
                status = "capped"
                break
            offset += ps
        stats[src] = {
            "status": status,
            "fetched": fetched,
            "pages": pages,
            "total": total,
            "capped": capped,
            "coverage": round(fetched / total, 3) if total else None,
        }
    return raw, stats


def digest_of(keys) -> str:
    h = hashlib.sha256()
    for k in sorted(keys):
        h.update(k.encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()[:16]


def write_pool_csv(path: Path, records) -> None:
    cols = ["rank", "year", "type", "title", "authors", "venue", "doi", "url",
            "is_oa", "citations", "relevance", "sources", "in_library"]
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for r in records:
            w.writerow([
                r.get("rank"), r.get("year") or "", r.get("type") or "",
                r.get("title") or "", "; ".join(r.get("authors") or [])[:200],
                r.get("venue") or "", r.get("doi") or "", r.get("url") or "",
                "Y" if r.get("is_oa") else "N", r.get("citations") or 0,
                r.get("relevance") or 0, "/".join(r.get("source") or []),
                "Y" if r.get("in_library") else "N",
            ])


def main() -> int:
    setup_stdout()
    ap = argparse.ArgumentParser(description="穷尽检索：全量候选池 + 可复现快照")
    ap.add_argument("--root", default="", help="调研库根目录")
    ap.add_argument("--query", action="append", default=[], help="检索式，可多次传入")
    ap.add_argument("--from-date", default="", help="YYYY-MM-DD，限定起始时间")
    ap.add_argument("--sources", default="all", help="all 或逗号分隔")
    ap.add_argument("--kind", default="paper", choices=["paper", "material", "all"])
    ap.add_argument("--max-pages", type=int, default=40, help="每个源最多翻多少页")
    ap.add_argument("--max-per-source", type=int, default=1000,
                    help="每源封顶条数，默认 1000；0 为不封顶，配合 --max-pages 用")
    ap.add_argument("--mailto", default="", help="OpenAlex/Crossref 礼貌池邮箱")
    ap.add_argument("--reuse", action="store_true", help="快照已存在时直接复用（默认行为）")
    ap.add_argument("--refresh", action="store_true", help="忽略已有快照，重新检索")
    ap.add_argument("--verify", action="store_true", help="只校验已有快照与候选池是否一致")
    args = ap.parse_args()

    root = ensure_tree(find_root(args.root) if args.root else Path.cwd())
    idx = root / DIR_INDEX
    snap_path, pool_path = idx / SNAPSHOT, idx / POOL_JSON

    # ---- 校验模式：只比对，不发请求
    if args.verify:
        snap = load_json(snap_path, default=None)
        pool = load_json(pool_path, default=[]) or []
        if not snap:
            print("没有检索快照，先跑一次 harvest.py。")
            return 1
        dg = digest_of([r["key"] for r in pool])
        same = dg == snap.get("digest")
        print_table(
            ["项", "值"],
            [
                ("快照时间", snap.get("created_at", "")),
                ("检索式", " | ".join(snap.get("queries") or [])),
                ("时间窗起点", snap.get("from_date") or "不限"),
                ("候选池条数", len(pool)),
                ("快照记录条数", snap.get("deduped")),
                ("快照摘要", snap.get("digest")),
                ("当前摘要", dg),
                ("一致性", "一致" if same else "不一致"),
            ],
        )
        return 0 if same else 2

    # ---- 复用模式：默认复用，保证不同人拿到同一份集合
    if snap_path.exists() and not args.refresh:
        snap = load_json(snap_path, default={}) or {}
        pool = load_json(pool_path, default=[]) or []
        print(f"复用已有快照（{snap.get('created_at', '')}）：{len(pool)} 条，摘要 {snap.get('digest')}")
        print("如需重新检索，加 --refresh。")
        return 0

    if not args.query:
        print("至少给一个 --query。")
        return 1

    if args.sources == "all":
        pool = []
        if args.kind in ("paper", "all"):
            pool += PAPER_SOURCES
        if args.kind in ("material", "all"):
            pool += MATERIAL_SOURCES
        sources = list(dict.fromkeys(pool))
    else:
        sources = [s.strip() for s in args.sources.split(",") if s.strip()]

    print(f"检索式 {len(args.query)} 条 × 源 {len(sources)} 个，开始翻页……")
    raw, stats = harvest(args.query, sources, args.from_date, args.mailto,
                         args.kind, args.max_pages, args.max_per_source)
    records = merge(raw)
    deduped = len(records)
    records = score_records(records, " ".join(args.query), "balanced")
    for i, r in enumerate(records, 1):
        r["rank"] = i
        r["key"] = record_key(r)
        r["doi"] = norm_doi(r.get("doi") or "")
        r.setdefault("abstract", "")
        r["in_library"] = False

    # 已入库条目回填，避免候选池与库内条目重复计数
    manifest = load_json(root / DIR_CACHE / "manifest_final.json", default=[]) or []
    have = {record_key(m) for m in manifest}
    hit = 0
    for r in records:
        if r["key"] in have:
            r["in_library"] = True
            hit += 1

    save_json(pool_path, records)
    write_pool_csv(idx / POOL_CSV, records)
    # 兼容 acquire.py 的输入路径
    save_json(root / DIR_CACHE / "search_raw" / "harvest_merged.json", records)

    snap = {
        "version": 1,
        "created_at": now_str(),
        "queries": args.query,
        "from_date": args.from_date,
        "kind": args.kind,
        "sources": stats,
        "raw": len(raw),
        "deduped": deduped,
        "in_library": hit,
        "digest": digest_of([r["key"] for r in records]),
        "policy": "开放源翻页至穷尽；闭源库（CNKI/万方/维普等）不可程序化穷尽，见 05_报告/文献获取指引.md",
    }
    save_json(snap_path, snap)

    def pct(v):
        if v.get("coverage") is None:
            return "-"
        c = v["coverage"] * 100
        return f"{c:.1f}%" if c < 10 else f"{int(c)}%"

    print_table(
        ["源", "命中总数", "已抓", "覆盖率", "页数", "状态"],
        [(k, v.get("total") if v.get("total") is not None else "-",
          v.get("fetched"), pct(v), v.get("pages"), v.get("status", "")[:24])
         for k, v in stats.items()],
    )
    print(f"\n原始 {len(raw)} 条 → 去重 {deduped} 条 → 候选池 {pool_path}")
    print(f"其中已入库 {hit} 条；检索快照 {snap_path}")
    print(f"摘要 {snap['digest']}")
    capped = [k for k, v in stats.items() if v.get("capped")]
    if capped:
        print(f"注意：{', '.join(capped)} 达到单源上限 {args.max_per_source} 条，尚未抓完；"
              f"要更多就调大 --max-per-source 或设 0。")
    print("口径：索引表覆盖上述开放源在给定检索式下的可抓取全集；"
          "闭源库（CNKI/万方/维普等）无法程序化穷尽，走 channels.py 的人工通道。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
