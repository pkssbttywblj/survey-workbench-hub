#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""概念块：把研究主题拆成若干概念，块内同义词取并、块间取交。

为什么需要这一层：
- 一条长串丢给 API，DOAJ 这类严格 AND 的源直接返回 0 条；
  Crossref 这类相关性源会把限定词稀释掉——查「贝叶斯优化 × 固体火箭发动机」
  的前 20 条里有 9 条只是「固体火箭发动机优化」，跟贝叶斯无关。
- 只写一种叫法也会漏：同一概念在不同论文里叫
  Bayesian optimization / surrogate-based optimization / Kriging / 代理模型。
- 缩写会撞车：SRM 既是 solid rocket motor，也是 switched reluctance motor，
  只按缩写匹配会把电机论文收进火箭发动机的库。

用法约定：
    --concept "Bayesian optimization|surrogate model|Kriging|代理模型"
    --concept "solid rocket motor|solid propellant|SRM|-switched reluctance|-electrolyte"

`|` 分隔同义词（OR），`-` 开头的是排除词：命中排除词的条目不算符合该概念。
块与块之间是 AND。组合用于发检索请求，命中判定在本地重做一遍，
只有标题或摘要里每块都命中至少一个词、且没有命中任何排除词，才算符合条件。
"""
from __future__ import annotations

import re
import unicodedata

CJK = re.compile(r"[\u4e00-\u9fff]")
DASHES = re.compile(r"[\u2010-\u2015\u2212]")
SPACES = re.compile(r"\s+")


ABBR = re.compile(r"^[A-Z]{2,5}$")


def is_abbr(term: str) -> bool:
    """纯大写短词（SRM / DNN / UAV）——这类词往往有多个含义。"""
    return bool(ABBR.fullmatch(term.strip()))


def parse_concept(spec: str) -> dict:
    """`a|b|-c|+d` → {'terms': [...], 'exclude': [...], 'force': [...]}。

    - 正向词：参与检索与命中判定，第一个视为主词；
    - `-` 排除词：命中即判该块不成立（治缩写撞车，如 -switched reluctance）；
    - `+` 强制词：让缩写不依赖全称词陪同（如 +SRM）。
    """
    terms, exclude, force, seen = [], [], [], set()
    for raw in spec.split("|"):
        item = raw.strip()
        if not item:
            continue
        head = item[0]
        if head in "-+" and len(item) > 1:
            term = item[1:].strip()
            bucket = exclude if head == "-" else force
            key = head + term.lower()
        else:
            term, bucket, key = item, terms, "t" + item.lower()
        if not term or key in seen:
            continue
        seen.add(key)
        bucket.append(term)
        if head == "+" and term not in terms:
            terms.append(term)
    return {"terms": terms, "exclude": exclude, "force": force}


def norm_text(text: str) -> str:
    """统一大小写、连字符、重音与空白，让 solid-propellant 与 solid propellant 等价。"""
    s = unicodedata.normalize("NFKD", str(text or ""))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = DASHES.sub(" ", s)
    s = s.replace("‐", " ").replace("-", " ")
    s = s.replace("/", " ").replace("_", " ")
    s = s.lower()
    return SPACES.sub(" ", s).strip()


def term_hits(term: str, text: str) -> bool:
    """术语是否出现在文本里。

    - 中文没有词边界，按子串判断；
    - 英文用词边界，避免 AI 命中 said / available 这类误判；
    - 允许复数后缀（motor/motors），不放开其他变形。
    """
    t, x = norm_text(term), norm_text(text)
    if not t or not x:
        return False
    if CJK.search(t):
        return t in x
    pattern = r"(?<![a-z0-9])" + re.escape(t) + r"(?:s|es)?(?![a-z0-9])"
    return re.search(pattern, x) is not None


def match_block(text: str, block: dict) -> str | None:
    """返回该块命中的第一个正向词；命中排除词或没命中任何正向词则返回 None。

    缩写（全大写短词）默认不单独作数：SRM 既是固体火箭发动机，也是开关磁阻电机、
    代理稳健性度量、空间参考模型。只有在同块出现全称词（或用户用 +SRM 显式强制）时，
    缩写命中才被采信——这块是整个判定最容易出错的地方，宁严勿松。
    """
    for bad in block.get("exclude") or []:
        if term_hits(bad, text):
            return None

    forced = set(block.get("force") or [])
    terms = block.get("terms") or []
    strong = [t for t in terms if t not in forced and not is_abbr(t)]
    abbrs = [t for t in terms if t not in forced and is_abbr(t)]

    for term in terms:
        if term in forced and term_hits(term, text):
            return term
    for term in strong:
        if term_hits(term, text):
            return term
    # 块内没有任何全称词时，缩写是唯一线索，只能采信
    if not strong:
        for term in abbrs:
            if term_hits(term, text):
                return term
    return None


def match_concepts(title: str, abstract: str, blocks: list[dict]) -> dict | None:
    """每块都要命中才算符合条件。

    返回 {'matched': {...}, 'scope': 'title'|'abstract'}；不符合返回 None。
    scope 说明证据落在哪：标题单独就全命中记 title，靠摘要补齐记 abstract。
    """
    if not blocks:
        return None
    on_title = [match_block(title or "", b) for b in blocks]
    if all(on_title):
        return {"matched": {str(i): t for i, t in enumerate(on_title)}, "scope": "title"}

    joined = f"{title or ''} {abstract or ''}"
    on_all = [match_block(joined, b) for b in blocks]
    if all(on_all):
        return {"matched": {str(i): t for i, t in enumerate(on_all)}, "scope": "abstract"}
    return None


def missing_blocks(title: str, abstract: str, blocks: list[dict]) -> list[int]:
    """哪几块没命中，用于解释某条为什么被过滤。"""
    joined = f"{title or ''} {abstract or ''}"
    return [i for i, b in enumerate(blocks) if match_block(joined, b) is None]


def expand_combos(blocks: list[dict], max_combos: int = 80) -> list[tuple[str, ...]]:
    """生成检索组合，只用正向词。

    排序按「各块取值位置之和」升序——主词组合（第 0 个 × 第 0 个）最先跑，
    被 max_combos 截断时砍掉的是最边缘的同义词搭配，而不是核心组合。
    """
    terms = [b.get("terms") or [] for b in blocks]
    if not terms or any(not t for t in terms):
        return []
    combos: list[tuple[tuple[str, ...], int]] = []

    def walk(i: int, cur: list[str], cost: int) -> None:
        if i == len(terms):
            combos.append((tuple(cur), cost))
            return
        for j, term in enumerate(terms[i]):
            cur.append(term)
            walk(i + 1, cur, cost + j)
            cur.pop()

    walk(0, [], 0)
    combos.sort(key=lambda x: (x[1], sum(len(t) for t in x[0])))
    out = [c for c, _ in combos]
    return out[:max_combos] if max_combos else out


def combo_query(combo: tuple[str, ...]) -> str:
    """组合 → 一条检索式。短语原样保留，源端按词 AND，本地再严格判定。"""
    return " ".join(combo)


def coverage_report(records: list[dict], blocks: list[dict]) -> list[tuple[str, int]]:
    """每块里各同义词分别支撑了多少条，用来看哪些叫法真正有量。"""
    rows = []
    for i, block in enumerate(blocks):
        for term in block.get("terms") or []:
            n = sum(1 for r in records
                    if (r.get("concept_match") or {}).get(str(i)) == term)
            rows.append((f"块{i + 1} · {term}", n))
    return rows


def describe(blocks: list[dict]) -> str:
    """一行概括概念块，用于日志与快照。"""
    parts = []
    for i, b in enumerate(blocks, 1):
        s = f"块{i} {len(b.get('terms') or [])}词"
        if b.get("exclude"):
            s += f"/排除{len(b['exclude'])}"
        if b.get("force"):
            s += f"/强制{len(b['force'])}"
        parts.append(s)
    return " × ".join(parts)
