#!/usr/bin/env python3
"""Phase 2 for the Russian pack: ru.wiktionary definitions + answer-eligibility.

Russian has no WordNet, so meaning/sense data comes from Russian Wiktionary via the
MediaWiki API. Two jobs, both driven by that one lookup (mirrors the English chain
of WordNet+Wiktionary senses):

  1. Definitions -> assets/dictionaries/russian/dictionary.jsonl gets real senses,
     so the in-game '?' shows a gloss instead of 'no definition'. Covers every
     allowed guess (a player can guess any valid word).
  2. Answer eligibility -> filter tiers.json. A word is answer-eligible iff it has a
     RUSSIAN part-of-speech category (существительное/прилагательное/глагол/наречие/
     числительное) AND is not obscene. This keeps real words that merely look like
     names (карла='карлик', стоун=unit of mass) while dropping proper-noun-only
     entries (москва = Топонимы only, no Russian-noun category; lowercase names are
     simply absent from Wiktionary) and gating мат/vulgar terms. Words stay valid
     GUESSES either way — only the ANSWER pool is filtered.

Results are cached in data/cache/ru_wiktionary.json (committed, so rebuilds are
offline and don't re-hit Wikimedia). Re-run to fetch only newly-added words.

Run:  python3 scripts/enrich_russian.py [--assets DIR] [--limit N]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://ru.wiktionary.org/w/api.php"
UA = "yawop-dict/0.2 (personal Wordle-style game; https://github.com/anverx/yawop)"
BATCH = 40

# --- category signals for eligibility ---
def _russian_pos(cats: list[str]) -> str:
    """The word's Russian part of speech (label) if it has a Russian POS category."""
    pos = [("существительное", "существительн"), ("прилагательное", "прилагательн"),
           ("глагол", "глагол"), ("наречие", "наречи"), ("числительное", "числительн")]
    for c in cats:
        if "Русск" in c:
            for label, key in pos:
                if key in c:
                    return label
    return ""


# Strict VULGARITY only (мат / taboo / vulgar), matching how English gates
# vulgar/anatomical words. Deliberately NOT "Бранные выражения" (invective) or
# "Оскорбления" — those are mild insults (баран=ram, козёл=goat, идиот) that stay
# normal answers, exactly as English keeps "idiot"/"moron".
_OBSCENE = re.compile(r"Матерн|Вульгаризм|Обсценн|Табуированн")


def is_obscene(cats: list[str]) -> bool:
    return any(_OBSCENE.search(c) for c in cats)


# --- wikitext -> clean glosses (the 'Значение' section of the Russian entry) ---
# Many entries define a word entirely through a RELATIONAL template rather than free
# text: {{t:=|синоним}} ("same as"), {{умласк.|ru|база}} (diminutive), {{действие|
# глаг}} ("action of"), {{хим-элем|…|gloss}}, etc. Rendering these to Russian text
# (instead of deleting the template, which leaves an empty gloss, e.g. мотор, велик,
# ножик) is what recovers those definitions. Style/domain LABELS ({{разг.}}, {{устар.}})
# carry no content and are still dropped by the generic template strip below.
_ANCHOR = re.compile(r"#.*$")
_REL_PREFIX = {"умласк": "уменьшительно-ласкательное к", "ласк": "ласкательное к",
               "уменьш": "уменьшительное к", "увелич": "увеличительное к"}
# Structural/noise templates carry no gloss text -> drop (examples, bolding, dashes).
_DROP = {"-", "--", "!", "lang", "помета", "выдел", "пример", "илл", "nobr"}
# Style/domain labels (пометы) whose displayed abbreviation differs from the template
# name. Everything else keeps its own name verbatim (разг., устар., спец., ...).
_LABEL_ALIAS = {"п": "перен."}  # {{п.}} = переносное значение


def _tmpl_text(inner: str) -> str | None:
    """Render a template to plain text, or None to drop it. Three kinds: a
    definition-bearing template (synonym/diminutive/...) -> its gloss; a style/domain
    label ({{разг.|ru}}/{{устар.|ru}}) -> the abbreviation, kept because the register
    IS informative; anything else (examples, bolding) -> None. `inner` is the text
    between {{ }}, [[ ]]-cleaned."""
    parts = inner.split("|")
    key = parts[0].strip().rstrip(".").lower()
    args = [p.strip() for p in parts[1:] if "=" not in p]  # positional params only
    nonempty = [a for a in args if a]

    def tail(skip_lang: bool = True) -> list[str]:
        xs = args[1:] if (skip_lang and args and args[0] in ("ru", "")) else args
        return [_ANCHOR.sub("", x).strip() for x in xs if x]

    if key in ("t:=", "==="):                       # synonym (+ optional full gloss)
        return ", ".join(_ANCHOR.sub("", x).strip() for x in nonempty) or None
    if key == "то же":
        return "то же, что " + ", ".join(nonempty) if nonempty else None
    if key in _REL_PREFIX:
        b = tail()
        return _REL_PREFIX[key] + " " + b[0] if b else None
    if key == "действие":
        b = tail(skip_lang=False)
        return "действие по значению глагола " + b[0] if b else None
    if key == "дееприч":
        b = tail(skip_lang=False)
        return "деепричастие от " + b[0] if b else None
    if key == "соотн":
        b = tail(skip_lang=False)
        return "соотносящийся с " + b[0] if b else None
    if key == "хим-элем":                           # positional: number, symbol, gloss
        return (nonempty[2] if len(nonempty) >= 3 else nonempty[-1]) if nonempty else None
    if key in _DROP:
        return None
    if all(p in ("", "ru") for p in args):          # style/domain помета, e.g. {{разг.|ru}}
        return _LABEL_ALIAS.get(key, parts[0].strip())
    return None


def _render_pass(m: "re.Match") -> str:
    r = _tmpl_text(m.group(1))
    return r if r is not None else m.group(0)


def _clean(s: str) -> str:
    s = re.sub(r"\[\[[^\]|]*\|([^\]]*)\]\]", r"\1", s)  # [[a|b]] -> b
    s = re.sub(r"\[\[([^\]]*)\]\]", r"\1", s)            # [[a]] -> a
    s = s.replace("{{!}}", "")                           # pipe-escape, else it blocks rendering
    for _ in range(2):                                   # render def templates to text first
        s = re.sub(r"\{\{([^{}]*)\}\}", _render_pass, s)
    for _ in range(3):                                   # drop remaining label templates
        s = re.sub(r"\{\{[^{}]*\}\}", "", s)
    s = re.sub(r"''+", "", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = re.sub(r"\s*\[\d+\]", "", s)                     # trailing sense refs [1]
    s = re.sub(r"\s*\{\{.*$", "", s)                     # dangling unclosed {{template
    s = re.sub(r"\s*\}\}.*$", "", s)
    s = re.sub(r"\s+", " ", s)
    s = re.sub(r"^(?:и|или|а|но)\s+", "", s.strip())  # leading conjunction left by a stripped label
    return s.strip(" .,;—- ")


# POS of the homonym BLOCK that owns the glosses, read straight from the wikitext
# (morphology template {{сущ…}}/{{гл…}}/{{прил…}} or the {{з|(…)}} section header).
# Homonyms like пасть carry BOTH "Русские существительные" and "Русские глаголы"
# page categories, so a word-level category scan mislabels every sense. The glosses
# we extract come from ONE block, so the POS must come from that same block.
_POS_SIGNALS = [
    ("существительное", re.compile(r"\{\{\s*сущ|\(\s*существительное", re.I)),
    ("прилагательное", re.compile(r"\{\{\s*прил|\(\s*прилагательное", re.I)),
    ("глагол", re.compile(r"\{\{\s*гл[\s|{-]|\(\s*глагол", re.I)),
    ("наречие", re.compile(r"\{\{\s*(нареч|adv)|\(\s*наречие", re.I)),
    ("числительное", re.compile(r"\{\{\s*числ|\(\s*числительное", re.I)),
]


def parse_entry(wikitext: str) -> tuple[str, list[str]]:
    """(block POS, glosses) from the first Значение of the Russian section. POS is
    taken from the text PRECEDING that Значение (its own homonym block), so it always
    matches the senses we return even for multi-POS homonyms."""
    parts = re.split(r"\n=\s*\{\{-ru-\}\}", wikitext)
    body = parts[1] if len(parts) > 1 else wikitext
    m = re.search(r"=+\s*Значение\s*=+(.*?)(\n=+[^=]|\Z)", body, re.S)
    if not m:
        return "", []
    before = body[:m.start()]
    pos, best = "", -1
    for label, rx in _POS_SIGNALS:
        hits = list(rx.finditer(before))
        if hits and hits[-1].start() > best:  # signal closest to the Значение wins
            best, pos = hits[-1].start(), label
    out = []
    for line in m.group(1).splitlines():
        line = line.strip()
        if line.startswith("#") and not line.startswith("#*") and not line.startswith("#:"):
            g = _clean(line.lstrip("# ").strip())
            if g and len(g) > 1:
                out.append(g)
    return pos, out


_last_continue: dict | None = None


def _api(params: dict) -> dict:
    """One query request; stash any continuation block for the caller to resume."""
    global _last_continue
    params = dict(params, format="json", action="query")
    req = urllib.request.Request(API + "?" + urllib.parse.urlencode(params), headers={"User-Agent": UA})
    for attempt in range(4):
        try:
            data = json.load(urllib.request.urlopen(req, timeout=60))
            _last_continue = data.get("continue")
            return data.get("query", {})
        except Exception:  # noqa: BLE001
            if attempt == 3:
                raise
            time.sleep(2 * (attempt + 1))
    return {}


def _title_map(q: dict, batch: list[str]) -> dict:
    """word -> resolved page title (following normalize + redirect, e.g. актер->актёр)."""
    norm = {n["from"]: n["to"] for n in q.get("normalized", [])}
    redir = {r["from"]: r["to"] for r in q.get("redirects", [])}
    return {w: redir.get(norm.get(w, w), norm.get(w, w)) for w in batch}


def _fetch_glosses(batch: list[str]) -> dict:
    q = _api(dict(redirects=1, prop="revisions", rvprop="content", rvslots="main",
                  titles="|".join(batch)))
    tmap = _title_map(q, batch)
    pages = {p["title"]: p for p in q.get("pages", {}).values()}
    out = {}
    for w in batch:
        p = pages.get(tmap[w])
        try:
            out[w] = parse_entry(p["revisions"][0]["slots"]["main"]["*"]) if p and "revisions" in p else ("", [])
        except Exception:  # noqa: BLE001
            out[w] = ("", [])
    return out


def _fetch_categories(batch: list[str]) -> dict:
    """Categories per word, FOLLOWING continuation — a batched prop=categories query
    caps total categories per response, so without this most pages come back empty."""
    by_title: dict[str, list[str]] = {}
    params = dict(redirects=1, prop="categories", cllimit="max", titles="|".join(batch))
    tmap = None
    while True:
        q = _api(params)
        if tmap is None:
            tmap = _title_map(q, batch)
        for p in q.get("pages", {}).values():
            by_title.setdefault(p["title"], []).extend(
                c["title"].replace("Категория:", "") for c in p.get("categories", []))
        if _last_continue:
            params.update(_last_continue)
        else:
            break
    return {w: (by_title.get(tmap[w], []), tmap[w]) for w in batch}


def fetch(words: list[str], cache: dict, glosses: bool = True, need_page: bool = False) -> None:
    """need_page: also (re)fetch categories for entries that lack the resolved page title."""
    need_gloss = [w for w in words if "gloss_pos" not in cache.get(w, {})] if glosses else []
    need_cats = [w for w in words if not cache.get(w, {}).get("cats_done")
                 or (need_page and "page" not in cache.get(w, {}))]
    print(f"ru.wiktionary: {len(words)} words | {len(need_gloss)} glosses, {len(need_cats)} categories to fetch",
          file=sys.stderr)
    for i in range(0, len(need_gloss), BATCH):
        batch = need_gloss[i:i + BATCH]
        gl = _fetch_glosses(batch)
        for w in batch:
            pos, gs = gl[w]
            e = cache.setdefault(w, {})
            e["glosses"], e["gloss_pos"] = gs, pos
        time.sleep(0.3)
        if i % (BATCH * 10) == 0:
            print(f"  glosses {min(i + BATCH, len(need_gloss))}/{len(need_gloss)}", file=sys.stderr)
    for i in range(0, len(need_cats), BATCH):
        batch = need_cats[i:i + BATCH]
        cats = _fetch_categories(batch)
        for w in batch:
            e = cache.setdefault(w, {})
            e["cats"], e["page"] = cats[w]  # page = title after redirects (домов -> дом)
            e["cats_done"] = True
        time.sleep(0.3)
        if i % (BATCH * 10) == 0:
            print(f"  categories {min(i + BATCH, len(need_cats))}/{len(need_cats)}", file=sys.stderr)


def main() -> int:
    root = Path(__file__).resolve().parents[2]
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--assets", default=str(root / "assets" / "dictionaries"))
    ap.add_argument("--cache", default=str(root / "pipeline" / "data" / "cache" / "ru_wiktionary.json"))
    ap.add_argument("--limit", type=int, default=0, help="fetch at most N new words (0 = all)")
    args = ap.parse_args()

    pack = Path(args.assets) / "russian"
    # Define/eligibility-check the dictionary HEADWORDS (base forms), not the full guess
    # list -- allowed_guesses.txt now holds every inflected form too, far too many to
    # fetch. build_russian writes base_forms.txt; fall back to allowed_guesses.txt.
    src = pack / "base_forms.txt" if (pack / "base_forms.txt").exists() else pack / "allowed_guesses.txt"
    headwords = [w.strip() for w in src.read_text("utf-8").splitlines() if w.strip()]
    tiers_data = json.loads((pack / "tiers.json").read_text("utf-8"))

    cache_path = Path(args.cache)
    cache = json.loads(cache_path.read_text("utf-8")) if cache_path.exists() else {}

    # 0. Plural look-alikes build_russian blocked as guesses (стол+ы probing a 4-letter word).
    # Re-admit those ru.wiktionary has its own Russian ENTRY for (a POS category, not just a
    # form page): селям, умами, расам read as plurals only to pymorphy; торги/кадры/нравы
    # are plurals with a meaning of their own. They become guesses with definitions.
    lk = pack / "plural_lookalikes.txt"
    lookalikes = [w.strip() for w in lk.read_text("utf-8").splitlines() if w.strip()] if lk.exists() else []
    fetch(lookalikes, cache, glosses=False, need_page=True)
    # Its OWN page: redirects are followed (for ё pages), so домов lands on дом -- not a rescue.
    rescued = [w for w in lookalikes if _russian_pos(cache.get(w, {}).get("cats", []))
               and cache[w].get("page", "").replace("ё", "е") == w]
    if rescued:
        ag = pack / "allowed_guesses.txt"
        guesses = {w.strip() for w in ag.read_text("utf-8").splitlines() if w.strip()}
        ag.write_text("\n".join(sorted(guesses | set(rescued))) + "\n", encoding="utf-8")
        headwords = sorted(set(headwords) | set(rescued))

    words = headwords if not args.limit else headwords[:args.limit]
    fetch(words, cache)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(cache, ensure_ascii=False, sort_keys=True), encoding="utf-8")

    # 1. dictionary.jsonl — real senses for every headword that has them.
    with (pack / "dictionary.jsonl").open("w", encoding="utf-8") as f:
        for w in headwords:
            info = cache.get(w, {})
            # Prefer the POS of the gloss block (correct for homonyms like пасть);
            # fall back to the page-category scan for older cache entries.
            pos = info.get("gloss_pos") or _russian_pos(info.get("cats", []))
            # re-run _clean: cached glosses predate the dangling-template hardening
            senses = [{"pos_label": pos, "definition": d, "source": "ru.wiktionary"}
                      for d in (_clean(g) for g in info.get("glosses", [])) if len(d) > 1]
            f.write(json.dumps({"word": w, "senses": senses}, ensure_ascii=False) + "\n")

    # 2. tiers.json — answer-eligible = a Russian common word (has a POS category).
    # Vulgar words are KEPT in the pool (not deleted) and mature-gated at pick time
    # via blocklist_solutions.txt below — the English model: excluded from default
    # answers, surfaced only in adult mode.
    def eligible(w: str) -> bool:
        return bool(_russian_pos(cache.get(w, {}).get("cats", [])))

    dropped_name = 0
    new_tiers = {}
    for tier, ws in tiers_data["tiers"].items():
        kept = [w for w in ws if eligible(w)]
        dropped_name += len(ws) - len(kept)
        new_tiers[tier] = kept
    was = sum(len(v) for v in new_tiers.values()) + dropped_name
    tiers_data["tiers"] = new_tiers
    tiers_data["counts"] = {t: len(v) for t, v in new_tiers.items()}
    (pack / "tiers.json").write_text(json.dumps(tiers_data, ensure_ascii=False, indent=2), encoding="utf-8")

    # 3. Mature-gate: merge the pool's vulgar words into the shared, runtime
    # blocklist_solutions.txt (Cyrillic can't collide with the English entries).
    answers_now = {w for ws in new_tiers.values() for w in ws}
    vulgar = sorted(w for w in answers_now if is_obscene(cache.get(w, {}).get("cats", [])))
    blk = Path(args.assets) / "blocklist_solutions.txt"
    existing = [ln for ln in (blk.read_text("utf-8").splitlines() if blk.exists() else [])]
    merged = existing + [w for w in vulgar if w not in set(existing)]
    blk.write_text("\n".join(merged) + "\n", encoding="utf-8")

    total = sum(len(v) for v in new_tiers.values())
    defined = sum(1 for w in headwords if cache.get(w, {}).get("glosses"))
    print(f"russian: answers {total} (was {was}); dropped {dropped_name} non-eligible "
          f"(names/toponyms/absent). mature-gated {len(vulgar)} vulgar words (kept in pool).",
          file=sys.stderr)
    print(f"  definitions: {defined}/{len(headwords)} headwords have a gloss", file=sys.stderr)
    print(f"  plural look-alikes re-admitted as guesses: {len(rescued)}/{len(lookalikes)} "
          f"({' '.join(rescued)})", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
