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
import time
import urllib.parse
from collections import Counter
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
from concepts import (  # noqa: E402
    combo_query,
    coverage_report,
    describe,
    expand_combos,
    match_concepts,
    missing_blocks,
    parse_concept,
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
REJECTED_JSON = "候选池_未通过AND.json"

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
        consecutive_fail = 0
        total_fail = 0
        while pages < max_pages:
            page_items = 0
            for q in queries:
                items = []
                # 组合模式下每页要发 N 次请求，一次 429 就把整源判死太粗；
                # 单条重试两次，连续四轮全失败才放弃这个源
                for attempt in range(3):
                    try:
                        items = call_source(src, q, ps, from_date, offset, mailto, kind)
                        consecutive_fail = 0
                        break
                    except Exception as exc:
                        if attempt < 2:
                            time.sleep(1.2 * (attempt + 1))
                            continue
                        total_fail += 1
                        consecutive_fail += 1
                        status = f"FAIL {exc}"[:120]
                page_items += len(items)
                raw.extend(items)
                if consecutive_fail >= 4:
                    break
            fetched += page_items
            pages += 1
            if consecutive_fail >= 4:
                break
            if page_items == 0:
                break
            if max_per_source and fetched >= max_per_source:
                capped = True
                status = "capped"
                break
            offset += ps
        if total_fail and not status.startswith("FAIL"):
            status = f"ok（{total_fail} 条请求重试后仍失败）"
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


def fingerprint(queries, from_date, kind, sources, max_pages, max_per_source,
                concept_specs=None) -> str:
    """检索参数指纹。参数一变就不能复用旧候选池。

    为什么需要：只判断「快照文件存在」会让换主题也拿到上一份结果，
    比结果不一致更糟——用户以为查的是 A，实际拿到的是 B 的集合。
    """
    payload = json.dumps(
        {
            "queries": [q.strip().lower() for q in queries],
            "concepts": [c.strip().lower() for c in (concept_specs or [])],
            "from_date": from_date or "",
            "kind": kind,
            "sources": sorted(sources),
            "max_pages": max_pages,
            "max_per_source": max_per_source,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def resolve_sources(spec: str, kind: str) -> list[str]:
    if spec != "all":
        return [s.strip() for s in spec.split(",") if s.strip()]
    pool = []
    if kind in ("paper", "all"):
        pool += PAPER_SOURCES
    if kind in ("material", "all"):
        pool += MATERIAL_SOURCES
    return list(dict.fromkeys(pool))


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
    ap.add_argument("--concept", action="append", default=[],
                    help="概念块，块内用 | 分隔同义词，块间取交集；可多次传入。"
                         "例：--concept \"Bayesian optimization|surrogate model|代理模型\" "
                         "--concept \"solid rocket motor|固体推进剂\"")
    ap.add_argument("--max-combos", type=int, default=80,
                    help="概念组合上限，默认 80；0 为不限（块内词多时注意请求量）")
    ap.add_argument("--keep-all", action="store_true",
                    help="跳过本地 AND 校验，只登记不筛选（默认会剔除只命中部分概念的条目）")
    ap.add_argument("--from-date", default="", help="YYYY-MM-DD，限定起始时间")
    ap.add_argument("--sources", default="all", help="all 或逗号分隔")
    ap.add_argument("--kind", default="paper", choices=["paper", "material", "all"])
    ap.add_argument("--max-pages", type=int, default=0,
                    help="每个源最多翻多少页；0 为自动（概念模式 3 页/组合，普通模式 40）")
    ap.add_argument("--max-per-source", type=int, default=1000,
                    help="每源封顶条数，默认 1000；0 为不封顶，配合 --max-pages 用")
    ap.add_argument("--mailto", default="", help="OpenAlex/Crossref 礼貌池邮箱")
    ap.add_argument("--reuse", action="store_true", help="快照已存在且参数一致时复用（默认行为）")
    ap.add_argument("--refresh", action="store_true", help="忽略已有快照，重新检索")
    ap.add_argument("--verify", action="store_true", help="只校验已有快照与候选池是否一致")
    ap.add_argument("--force-merge", action="store_true",
                    help="参数与旧快照不同时，把新结果并入已有候选池而不是整体替换")
    ap.add_argument("--export", default="", metavar="FILE",
                    help="把候选池与快照导出成可分发基线（他人 --import 后得到同一份索引）")
    ap.add_argument("--import", dest="import_from", default="", metavar="FILE",
                    help="导入他人导出的基线，写入本库后直接 build_index")
    args = ap.parse_args()

    root = ensure_tree(find_root(args.root) if args.root else Path.cwd())
    idx = root / DIR_INDEX
    snap_path, pool_path = idx / SNAPSHOT, idx / POOL_JSON

    # ---- 导入基线：让不同人拿到逐条相同的候选池
    if args.import_from:
        src = Path(args.import_from).expanduser()
        if not src.exists():
            print(f"找不到基线文件：{src}")
            return 1
        bundle = load_json(src, default=None) or {}
        records = bundle.get("records") or []
        if not records:
            print("基线文件里没有 records，检查是不是 harvest.py --export 的产物。")
            return 1
        save_json(pool_path, records)
        write_pool_csv(idx / POOL_CSV, records)
        save_json(root / DIR_CACHE / "search_raw" / "harvest_merged.json", records)
        save_json(snap_path, bundle.get("snapshot") or {})
        print(f"已导入基线：{len(records)} 条，摘要 {bundle.get('digest')}，"
              f"来源 {bundle.get('snapshot', {}).get('created_at', '')}")
        print("下一步直接 build_index.py；如需核对完整性加 --verify。")
        return 0

    # ---- 导出基线：把候选池打成可转发的一个文件
    if args.export:
        snap = load_json(snap_path, default=None)
        pool = load_json(pool_path, default=[]) or []
        if not snap or not pool:
            print("没有候选池可导出，先跑一次 harvest.py。")
            return 1
        bundle = {
            "version": 1,
            "kind": "survey-workbench-baseline",
            "created_at": snap.get("created_at", ""),
            "digest": snap.get("digest"),
            "fingerprint": snap.get("fingerprint", ""),
            "snapshot": snap,
            "records": pool,
        }
        out = Path(args.export).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        save_json(out, bundle)
        size = out.stat().st_size / 1024
        print(f"已导出基线 {len(pool)} 条 / {size:.0f} KB → {out}")
        print(f"摘要 {snap.get('digest')}；把这份文件连同调研主题一起发给别人，"
              f"对方 --import 后索引表条目与本机一致。")
        return 0

    # ---- 校验模式：只比对，不发请求
    if args.verify:
        snap = load_json(snap_path, default=None)
        pool = load_json(pool_path, default=[]) or []
        if not snap:
            print("没有检索快照，先跑一次 harvest.py。")
            return 1
        dg = digest_of([r["key"] for r in pool])
        same = dg == snap.get("digest") and len(pool) == (snap.get("deduped") or 0)
        print_table(
            ["项", "值"],
            [
                ("快照时间", snap.get("created_at", "")),
                ("检索式", " | ".join((snap.get("queries") or [])[:3])
                 + (f" …共{len(snap.get('queries') or [])}条" if len(snap.get("queries") or []) > 3 else "")),
                ("概念块", " × ".join(
                    f"{len(b.get('terms') or [])}词" if isinstance(b, dict) else f"{len(b)}词"
                    for b in snap.get("concepts") or [])
                 or "未使用（普通检索）"),
                ("AND 过滤", (f"通过 {snap['and_filter'].get('kept')} / "
                              f"剔除 {snap['and_filter'].get('rejected')}")
                 if snap.get("and_filter") else "-"),
                ("时间窗起点", snap.get("from_date") or "不限"),
                ("参数指纹", snap.get("fingerprint") or "未记录（旧版快照）"),
                ("候选池条数", len(pool)),
                ("快照记录条数", snap.get("deduped")),
                ("快照摘要", snap.get("digest")),
                ("当前摘要", dg),
                ("一致性", "一致" if same else "不一致"),
            ],
        )
        return 0 if same else 2

    # ---- 复用模式：仅当检索参数完全一致才复用
    sources = resolve_sources(args.sources, args.kind)
    blocks = [b for b in (parse_concept(c) for c in args.concept) if b.get("terms")]
    combos = expand_combos(blocks, args.max_combos) if blocks else []
    queries = [combo_query(c) for c in combos] + list(args.query)
    # 组合模式下单个检索式已经很窄，两页足够；80 组合 × 40 页会把请求量放大到跑不完
    max_pages = args.max_pages or (2 if blocks else 40)
    # 组合模式下每条检索式都要抓，源级封顶没有意义，靠 max_pages 控制量
    per_source_cap = 0 if blocks else args.max_per_source
    fp_now = fingerprint(queries, args.from_date, args.kind, sources,
                         max_pages, per_source_cap, args.concept)

    if snap_path.exists() and not args.refresh and not args.force_merge:
        snap = load_json(snap_path, default={}) or {}
        pool = load_json(pool_path, default=[]) or []
        if not pool:
            print("快照还在但候选池缺失或为空，无法复用。加 --refresh 重新检索。")
            return 1
        # 已知参数集合：顶层 + 历次 --force-merge 的轮次
        known = {r.get("fingerprint") for r in (snap.get("rounds") or []) if r.get("fingerprint")}
        if snap.get("fingerprint"):
            known.add(snap["fingerprint"])
        if queries and known and fp_now not in known:
            old_q = " | ".join(snap.get("queries") or [])
            new_q = " | ".join(queries[:6]) + (" …" if len(queries) > 6 else "")
            print("检索参数与已有快照不同，不能直接复用：")
            print(f"  已有：{old_q}")
            print(f"  本次：{new_q}")
            print("请二选一：")
            print("  --refresh     按本次参数重新检索（旧候选池被替换）")
            print("  --force-merge 保留旧条目，把本次结果并入")
            return 3
        rounds = len(snap.get("rounds") or []) or 1
        print(f"复用已有快照（{snap.get('created_at', '')}）：{len(pool)} 条，"
              f"摘要 {snap.get('digest')}")
        print(f"该检索组合此前已抓过（共 {rounds} 轮检索），未重新发请求。"
              f"如需更新，加 --refresh。")
        return 0

    if not queries:
        print("至少给一个 --query 或 --concept。")
        return 1

    if blocks:
        print(f"概念块 {len(blocks)} 个（{describe(blocks)}）→ 组合 {len(combos)} 条")
    print(f"检索式 {len(queries)} 条 × 源 {len(sources)} 个，开始翻页……")
    raw, stats = harvest(queries, sources, args.from_date, args.mailto,
                         args.kind, max_pages, per_source_cap)
    records = merge(raw)
    deduped = len(records)

    # 先给全部记录打键：被过滤的条目也要能对上号、能复查
    for r in records:
        r["key"] = record_key(r)
        r["doi"] = norm_doi(r.get("doi") or "")
        r.setdefault("abstract", "")

    # 本地 AND 校验：只命中部分概念的不算符合条件，不进候选池
    rejected, filter_stats = [], {}
    if blocks and not args.keep_all:
        kept = []
        for r in records:
            m = match_concepts(r.get("title") or "", r.get("abstract") or "", blocks)
            if m:
                r["concept_match"] = m["matched"]
                r["match_scope"] = m["scope"]
                kept.append(r)
            else:
                r["missing_blocks"] = missing_blocks(
                    r.get("title") or "", r.get("abstract") or "", blocks)
                rejected.append(r)
        reason = Counter(tuple(r.get("missing_blocks") or []) for r in rejected)
        filter_stats = {
            "before": len(records),
            "kept": len(kept),
            "rejected": len(rejected),
            "reject_ratio": round(len(rejected) / max(1, len(records)), 3),
            "by_missing_blocks": {",".join(map(str, k)): v for k, v in reason.most_common(6)},
        }
        records = kept

    focus = " ".join([b["terms"][0] for b in blocks if b.get("terms")]) if blocks else " ".join(queries)
    records = score_records(records, focus, "balanced")
    for i, r in enumerate(records, 1):
        r["rank"] = i
        r["in_library"] = False

    # --force-merge：保留旧条目，把本次结果并进去（用于分多批补不同检索式）
    merged_in = 0
    if args.force_merge and pool_path.exists():
        old = load_json(pool_path, default=[]) or []
        have_new = {r["key"] for r in records}
        add_in = 0
        for r in old:
            if r.get("key") not in have_new:
                records.append(r)
                add_in += 1
        records.sort(key=lambda r: (-(r.get("relevance") or 0), -(r.get("citations") or 0),
                                    -(r.get("year") or 0)))
        for i, r in enumerate(records, 1):
            r["rank"] = i
        merged_in = add_in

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
    if rejected:
        # 单独留一份，便于复查「是不是误杀」——正文里没写全但确实相关的条目常在这里
        save_json(idx / REJECTED_JSON, rejected)

    # 轮次历史：--force-merge 会累积多批检索式，只留最后一轮会让旧指纹丢失、下次误拒
    rounds, first_at = [], now_str()
    if snap_path.exists() and not args.refresh:
        prev = load_json(snap_path, default={}) or {}
        rounds = list(prev.get("rounds") or [])
        first_at = prev.get("created_at") or first_at
        if not rounds and prev.get("fingerprint"):
            rounds = [{
                "created_at": prev.get("created_at", ""),
                "queries": prev.get("queries") or [],
                "from_date": prev.get("from_date", ""),
                "kind": prev.get("kind", "paper"),
                "fingerprint": prev.get("fingerprint"),
                "fetched": prev.get("deduped"),
                "pool_after": prev.get("deduped"),
                "digest": prev.get("digest"),
            }]
    cur_digest = digest_of([r["key"] for r in records])
    rounds.append({
        "created_at": now_str(),
        "queries": list(queries),
        "from_date": args.from_date,
        "kind": args.kind,
        "sources": sorted(sources),
        "fingerprint": fp_now,
        "fetched": deduped,
        "merged_from_previous": merged_in,
        "pool_after": len(records),
        "digest": cur_digest,
    })
    all_queries = list(dict.fromkeys(
        [q for r in rounds for q in (r.get("queries") or [])]
    ))

    snap = {
        "version": 2,
        "created_at": first_at,
        "updated_at": now_str(),
        "queries": all_queries,
        "concepts": blocks,
        "combos": len(combos),
        "and_filter": filter_stats,
        "from_date": args.from_date,
        "kind": args.kind,
        "sources": stats,
        "raw": len(raw),
        "deduped": len(records),
        "fetched_this_round": deduped,
        "merged_from_previous": merged_in,
        "in_library": hit,
        "fingerprint": fp_now,
        "rounds": rounds,
        "digest": cur_digest,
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
    print(f"\n原始 {len(raw)} 条 → 本轮去重 {deduped} 条"
          + (f"，并入旧条目 {merged_in} 条" if merged_in else "")
          + f" → 候选池 {len(records)} 条")
    if filter_stats:
        print(f"AND 校验：{filter_stats['before']} 条里通过 {filter_stats['kept']} 条，"
              f"剔除 {filter_stats['rejected']} 条（{filter_stats['reject_ratio'] * 100:.0f}%）；"
              f"被剔除的见 {REJECTED_JSON}")
        if filter_stats.get("by_missing_blocks"):
            miss = "、".join(f"缺块{k}={v}条" for k, v in filter_stats["by_missing_blocks"].items())
            print(f"  缺块分布：{miss}")
    if blocks and records:
        print_table(["概念 · 同义词", "支撑条数"], coverage_report(records, blocks))
    print(f"其中已入库 {hit} 条；检索快照 {snap_path}")
    print(f"摘要 {snap['digest']}")
    capped = [k for k, v in stats.items() if v.get("capped")]
    if capped and not blocks:
        print(f"注意：{', '.join(capped)} 达到单源上限 {args.max_per_source} 条，尚未抓完；"
              f"要更多就调大 --max-per-source 或设 0。")
    print("口径：索引表覆盖上述开放源在给定检索式下的可抓取全集；"
          "闭源库（CNKI/万方/维普等）无法程序化穷尽，走 channels.py 的人工通道。")
    print(f"要让他人拿到同一份集合：--export baseline.json 发出去，对方 --import 即可。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
