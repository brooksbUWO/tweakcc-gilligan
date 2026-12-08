#!/usr/bin/env python3
"""check_claims.py: gate a deliverable on claim provenance and blast-radius floors.

Input: a JSON file with "claims" and optional "decisions"; optional --prose file.
Exit codes: 0 pass, 1 gate failed (violations printed), 2 usage or input error,
3 terminated at the --max-seconds ceiling.

Claim categories:
  observation  needs "anchor" that resolves: "<path>:<line>" (file and line exist;
               optional "quote" must occur within 2 lines of it), "cmd: <command>"
               (needs non-empty "output"), "url: <url>" (needs "saved" local file), or
               "ctx: <prompt filename>" (needs "quote"; checked against the file when
               it is on disk, else the quote must hold at least 5 words).
  inference    needs "from": list of claim ids; grounded only if every ancestor is
               an observation.
  prior        no anchor; allowed, but nothing may depend on it.
  example-attribute
               one attribute of a cited source artifact; needs "source", "attribute"
               and "kind" (essential|incidental). Grounded like an observation when it
               carries a resolvable "anchor"; a row a decision depends on additionally
               needs "breaks_if_absent" (the test) and "verdict" (adopted|rejected).
Claim roles (optional "role", defaults to "positive"):
  positive            default floor (grounded category).
  negative            must be an inference with >= 2 distinct grounded observation ids
                      in "from" and a grounded "index_checked" observation id.
  capability_refusal  needs a "ctx:" anchor quoting the live tool manifest plus
                      "probe_anchor" ("cmd: ...") and non-empty "probe_output".
  causal              needs a grounded "isolation_anchor" claim id or "mechanism not
                      isolated" in "text".
  status              if anchored by "cmd:", needs non-empty "state_id".
  mutation            needs a resolvable "after_anchor" and "after_output" proving
                      post-mutation read-back state.
  universal           needs a non-empty "enumerated_set" list.
Decisions: each "depends_on" id must be grounded, or the gate fails. A decision naming
a source artifact in "cites" fails unless the table enumerates attributes for it.
Prose: a sentence with an absolute quantifier, a process claim ("I read", "verified"),
a negative/capability-refusal phrase, or a mutation/status phrase must carry a [c<n>]
tag naming a grounded claim with the strict matching role, or the gate fails. Undated deixis
("currently", "recently", "latest", "modern") outside exempt quotes fails the scan.
Quote exemption (--prose only): a well-formed <verbatim>/<source_quote> span is
data, not an assertion, so the sentence scan skips it when grounded in references/.
"""
import argparse
import json
import os
import re
import sys
import threading
import time

MAX_INPUT_BYTES = 2_000_000
CATEGORIES = {"observation", "inference", "prior", "example-attribute"}
ROLES = {
    "positive", "negative", "capability_refusal",
    "causal", "status", "mutation", "universal",
}
QUANTIFIERS = r"\b(every|never|always|all|none|must|cannot|therefore|regardless|impossible|only)\b"
PROCESS = (
    r"\b(I|we) (read|reviewed|verified|checked|opened|confirmed|tested)\b"
    r"|\b(was|were) (verified|checked|reviewed|confirmed|tested)\b"
)
NEGATIVE_REFUSAL = (
    r"\b(retired|blocked|unavailable|impossible|broken|deprecated)\b"
    r"|\b(lacks? permission|no permission|not permitted|not supported|unable to|read-only|create-only|does not allow)\b"
)
MUTATION_STATUS = (
    r"\b(is|was|were|has been|have been) "
    r"(updated|deleted|removed|replaced|scheduled|canceled|cancelled|configured|fixed)\b"
)
UNDATED_DEIXIS = r"\b(currently|recently|latest|modern)\b"
TAG = re.compile(r"\[(c\d+)\]")
CTX_MIN_WORDS = 5

DATA_TAGS = ("verbatim", "source_quote")
DATA_TAG = re.compile(
    r"<\s*(/?)(" + "|".join(DATA_TAGS) + r")\s*>", re.I)
REF_EXTS = (".md", ".txt", ".html", ".htm")
VERBATIM_WORD_CAP = 200
SOURCE_QUOTE_WORD_CAP = 60
SOURCE_QUOTE_SENTENCE_CAP = 3
AGGREGATE_WORD_FLOOR = 150
AGGREGATE_SHARE = 0.40


def _normalize(s: str) -> str:
    s = (s.replace("\u2018", "'").replace("\u2019", "'")
          .replace("\u201c", '"').replace("\u201d", '"')
          .replace("\u2013", "-").replace("\u2014", "-"))
    s = re.sub(r"<[^>]*>", " ", s)
    s = s.replace("*", "").replace("_", "").replace("`", "")
    s = s.lower()
    return " ".join(s.split())


def _sentence_count(text: str) -> int:
    return len([p for p in re.split(r"(?<=[.!?])\s+", text) if p.strip()])


def _reference_texts(prose_dir: str) -> list | None:
    folder = os.path.join(prose_dir, "references")
    if not os.path.isdir(folder):
        return None
    texts = []
    for name in sorted(os.listdir(folder)):
        p = os.path.join(folder, name)
        if not os.path.isfile(p):
            continue
        if not name.lower().endswith(REF_EXTS):
            continue
        if os.path.getsize(p) > MAX_INPUT_BYTES:
            continue
        with open(p, encoding="utf-8", errors="replace") as fh:
            texts.append(_normalize(fh.read()))
    return texts


def _scan_prose(prose: str, prose_dir: str, out: list, grounded: dict, by_id: dict) -> None:
    tokens = list(DATA_TAG.finditer(prose))
    spans = []
    open_tok = None
    void = False
    for t in tokens:
        closing = t.group(1) == "/"
        name = t.group(2).lower()
        if not closing:
            if open_tok is not None:
                void = True
                break
            open_tok = t
        else:
            if open_tok is None or open_tok.group(2).lower() != name:
                void = True
                break
            spans.append((open_tok.start(), t.end(),
                          open_tok.end(), t.start(), name))
            open_tok = None
    if not void and open_tok is not None:
        void = True
    if void:
        out.append("prose: data tags void: tag set is not well formed")
        _sentence_scan(prose, out, grounded, by_id)
        return

    inners = [(prose[s[2]:s[3]], s) for s in spans]
    aggregate = False
    if len(spans) >= 2:
        total = sum(len(inner.split()) for inner, _ in inners)
        whole = len(re.sub(r"<[^>]*>", " ", prose).split()) or 1
        if total > AGGREGATE_WORD_FLOOR and total / whole > AGGREGATE_SHARE:
            aggregate = True
            out.append("prose: data tags over aggregate cap: "
                       f"{total} inner words")

    refs = None if aggregate else _reference_texts(prose_dir)
    exempt = []
    if not aggregate:
        for inner, span in inners:
            name = span[4]
            words = len(inner.split())
            if name == "verbatim":
                over = words > VERBATIM_WORD_CAP
            else:
                over = (words > SOURCE_QUOTE_WORD_CAP
                        or _sentence_count(inner) > SOURCE_QUOTE_SENTENCE_CAP)
            if over:
                out.append("prose: data tag over cap: "
                           f"{name} span with {words} words")
                continue
            if refs is None:
                continue
            norm = _normalize(inner)
            if norm and any(norm in rt for rt in refs):
                exempt.append(span)
            else:
                out.append("prose: quote not grounded in references/: "
                           + inner.strip()[:80])

    segments = []
    cursor = 0
    for span in sorted(exempt):
        segments.append(prose[cursor:span[0]])
        cursor = span[1]
    segments.append(prose[cursor:])
    for seg in segments:
        _sentence_scan(seg, out, grounded, by_id)


def _sentence_scan(text: str, out: list, grounded: dict, by_id: dict) -> None:
    for sent in re.split(r"(?<=[.!?])\s+", text):
        s = sent.strip()
        if not s:
            continue
        if re.search(UNDATED_DEIXIS, s, re.I):
            out.append(f"prose: undated deixis: {s[:120]!r}")
        has_q = bool(re.search(QUANTIFIERS, s, re.I))
        has_p = bool(re.search(PROCESS, s))
        has_n = bool(re.search(NEGATIVE_REFUSAL, s, re.I))
        has_m = bool(re.search(MUTATION_STATUS, s, re.I))
        if has_q or has_p or has_n or has_m:
            tags = TAG.findall(s)
            if not tags:
                out.append(f"prose: untagged sentence: {s[:120]!r}")
            for t in tags:
                if not grounded.get(t):
                    out.append(f"prose: [{t}] is not grounded: {s[:120]!r}")
                else:
                    role = (by_id.get(t) or {}).get("role", "positive")
                    if has_n and role not in ("negative", "capability_refusal"):
                        out.append(f"prose: [{t}] role {role!r} invalid for negative/refusal sentence: {s[:100]!r}")
                    if has_m and role not in ("mutation", "status"):
                        out.append(f"prose: [{t}] role {role!r} invalid for mutation/status sentence: {s[:100]!r}")


def _arm_watchdog(max_seconds: float, probe_seconds: float) -> None:
    if max_seconds <= 0:
        print("error: --max-seconds must be greater than 0", file=sys.stderr)
        sys.exit(2)
    if probe_seconds < 0:
        print("error: --watchdog-probe must be at least 0", file=sys.stderr)
        sys.exit(2)
    timer = threading.Timer(max_seconds, lambda: os._exit(3))
    timer.daemon = True
    timer.start()
    if probe_seconds > 0:
        time.sleep(probe_seconds)


def _read(path: str) -> str:
    if os.path.getsize(path) > MAX_INPUT_BYTES:
        print(f"error: {path} exceeds {MAX_INPUT_BYTES} bytes", file=sys.stderr)
        sys.exit(2)
    with open(path, encoding="utf-8", errors="replace") as fh:
        return fh.read()


def _split_anchor(anchor: str):
    m = re.match(r"^(.*?):(\d+)$", anchor)
    if not m:
        return None, None
    return m.group(1), int(m.group(2))


def check_observation(c: dict, base: str, out: list) -> bool:
    anchor = (c.get("anchor") or "").strip()
    cid = c["id"]
    if not anchor:
        out.append(f"{cid}: observation without anchor")
        return False
    if anchor.startswith("cmd:"):
        if not (c.get("output") or "").strip():
            out.append(f"{cid}: cmd anchor without output")
            return False
        return True
    if anchor.startswith("ctx:") and _split_anchor(anchor)[0] is None:
        return check_ctx(c, anchor[4:].strip(), base, out)
    if anchor.startswith("url:"):
        saved = c.get("saved") or ""
        p = saved if os.path.isabs(saved) else os.path.join(base, saved)
        if not saved or not os.path.isfile(p):
            out.append(f"{cid}: url anchor without an existing saved copy ({saved!r})")
            return False
        return True
    path, line = _split_anchor(anchor)
    if path is None:
        out.append(f"{cid}: anchor {anchor!r} is not <path>:<line>, cmd:, or url:")
        return False
    p = path if os.path.isabs(path) else os.path.join(base, path)
    if not os.path.isfile(p):
        out.append(f"{cid}: anchored file does not exist: {path}")
        return False
    lines = _read(p).splitlines()
    if line < 1 or line > len(lines):
        out.append(f"{cid}: line {line} outside {path} ({len(lines)} lines)")
        return False
    quote = (c.get("quote") or "").strip()
    if quote:
        window = " ".join(lines[max(0, line - 3): line + 2])
        if quote not in window:
            out.append(f"{cid}: quote not found within 2 lines of {path}:{line}")
            return False
    return True


def check_ctx(c: dict, name: str, base: str, out: list) -> bool:
    cid = c["id"]
    quote = " ".join((c.get("quote") or "").split())
    if not name:
        out.append(f"{cid}: ctx anchor without a prompt filename")
        return False
    if not quote:
        out.append(f"{cid}: ctx anchor without quote")
        return False
    p = os.path.expanduser(name)
    p = p if os.path.isabs(p) else os.path.join(base, p)
    if os.path.isfile(p):
        if quote not in " ".join(_read(p).split()):
            out.append(f"{cid}: ctx quote not found in {name}")
            return False
        return True
    if len(quote.split()) < CTX_MIN_WORDS:
        out.append(f"{cid}: ctx quote under {CTX_MIN_WORDS} words, and {name} is not on disk to check it")
        return False
    return True


def check_example_attribute(c: dict, base: str, out: list, load_bearing: bool) -> bool:
    cid = c["id"]
    ok = True
    for field in ("source", "attribute", "kind"):
        if not (c.get(field) or "").strip():
            out.append(f"{cid}: example-attribute without {field!r}")
            ok = False
    if c.get("kind") not in (None, "essential", "incidental"):
        out.append(f"{cid}: kind must be 'essential' or 'incidental'")
        ok = False
    if load_bearing:
        if not (c.get("breaks_if_absent") or "").strip():
            out.append(f"{cid}: a decision depends on this attribute, so it needs 'breaks_if_absent'")
            ok = False
        if c.get("verdict") not in ("adopted", "rejected"):
            out.append(f"{cid}: a decision depends on this attribute, so it needs verdict adopted|rejected")
            ok = False
    if (c.get("anchor") or "").strip():
        ok = check_observation(c, base, out) and ok
    return ok


def check_role_floor(c: dict, by_id: dict, grounded: dict, base: str, out: list) -> bool:
    cid = c["id"]
    role = c.get("role", "positive")
    if role not in ROLES:
        out.append(f"{cid}: role must be one of {sorted(ROLES)}")
        return False
    if role == "positive":
        return True
    if role == "negative":
        srcs = c.get("from") or []
        obs = [s for s in srcs if grounded.get(s) and (by_id.get(s) or {}).get("category") == "observation"]
        idx = c.get("index_checked") or ""
        if len(set(obs)) < 2:
            out.append(f"{cid}: negative role requires at least 2 distinct grounded observations in 'from'")
            return False
        if not idx or not grounded.get(idx):
            out.append(f"{cid}: negative role requires a grounded 'index_checked' observation id")
            return False
        return True
    if role == "capability_refusal":
        anc = (c.get("anchor") or "").strip()
        p_anc = (c.get("probe_anchor") or "").strip()
        p_out = (c.get("probe_output") or "").strip()
        if not anc.startswith("ctx:"):
            out.append(f"{cid}: capability_refusal role requires 'ctx:' anchor quoting the live tool manifest")
            return False
        if not p_anc.startswith("cmd:") or not p_out:
            out.append(f"{cid}: capability_refusal role requires 'probe_anchor' (cmd:) and 'probe_output'")
            return False
        return True
    if role == "mutation":
        after_c = {
            "id": f"{cid}.after_anchor",
            "anchor": c.get("after_anchor"),
            "output": c.get("after_output"),
            "quote": c.get("after_quote"),
            "saved": c.get("after_saved"),
        }
        if not check_observation(after_c, base, out):
            out.append(f"{cid}: mutation role requires a resolvable 'after_anchor' read-back observation")
            return False
        return True
    if role == "status":
        if (c.get("anchor") or "").strip().startswith("cmd:") and not (c.get("state_id") or "").strip():
            out.append(f"{cid}: status role on a cmd: anchor requires 'state_id'")
            return False
        return True
    if role == "causal":
        iso = c.get("isolation_anchor") or ""
        txt = (c.get("text") or "").lower()
        if not (iso and grounded.get(iso)) and "mechanism not isolated" not in txt:
            out.append(f"{cid}: causal role requires grounded 'isolation_anchor' or 'mechanism not isolated' in text")
            return False
        return True
    if role == "universal":
        es = c.get("enumerated_set")
        if not isinstance(es, list) or not es:
            out.append(f"{cid}: universal role requires non-empty 'enumerated_set' list")
            return False
        return True
    return True


def run(data: dict, base: str, prose: str | None, prose_dir: str | None = None) -> list:
    out: list = []
    claims = data.get("claims")
    if not isinstance(claims, list) or not claims:
        return ["input has no non-empty 'claims' list"]
    by_id = {}
    for c in claims:
        cid = c.get("id")
        if not cid or cid in by_id:
            out.append(f"claim id missing or duplicate: {cid!r}")
            continue
        by_id[cid] = c
        if c.get("category") not in CATEGORIES:
            out.append(f"{cid}: category must be one of {sorted(CATEGORIES)}")
    load_bearing = set()
    for d in data.get("decisions") or []:
        load_bearing.update(d.get("depends_on") or [])
    grounded: dict = {}

    def is_grounded(cid: str, stack: tuple) -> bool:
        if cid in grounded:
            return grounded[cid]
        c = by_id.get(cid)
        if c is None:
            return False
        cat = c.get("category")
        if cat == "observation":
            g = check_observation(c, base, out)
        elif cat == "example-attribute":
            g = check_example_attribute(c, base, out, cid in load_bearing)
        elif cat == "prior":
            g = False
        elif cat == "inference":
            src = c.get("from") or []
            if not src:
                out.append(f"{cid}: inference without 'from'")
                g = False
            elif cid in stack:
                out.append(f"{cid}: inference cycle via {' -> '.join(stack + (cid,))}")
                g = False
            else:
                g = True
                for s in src:
                    if s not in by_id:
                        out.append(f"{cid}: from unknown claim {s!r}")
                        g = False
                    elif not is_grounded(s, stack + (cid,)):
                        g = False
        else:
            g = False
        grounded[cid] = g
        return g

    for cid in by_id:
        is_grounded(cid, ())
    for cid, c in by_id.items():
        if grounded.get(cid):
            if not check_role_floor(c, by_id, grounded, base, out):
                grounded[cid] = False
    sources = {}
    for c in claims:
        if c.get("category") == "example-attribute" and (c.get("source") or "").strip():
            sources.setdefault(c["source"].strip(), []).append(c["id"])
    for d in data.get("decisions") or []:
        did = d.get("id", "?")
        deps = d.get("depends_on") or []
        for src in d.get("cites") or []:
            if not sources.get(src):
                out.append(f"decision {did}: cites source {src!r} with no enumerated attributes")
        if not deps:
            out.append(f"decision {did}: no depends_on")
        for s in deps:
            if s not in by_id:
                out.append(f"decision {did}: depends on unknown claim {s!r}")
            elif not grounded.get(s):
                out.append(f"decision {did}: depends on ungrounded claim {s} ({by_id[s].get('category')})")
    if prose is not None:
        _scan_prose(prose, prose_dir or "", out, grounded, by_id)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Gate a deliverable on claim provenance and blast-radius floors.")
    ap.add_argument("claims", help="JSON file with claims and decisions")
    ap.add_argument("--prose", help="text or markdown file to scan for untagged assertions")
    ap.add_argument("--base", help="directory anchors are relative to (default: claims file dir)")
    ap.add_argument("--max-seconds", type=float, default=120)
    ap.add_argument("--watchdog-probe", type=float, default=0)
    a = ap.parse_args()
    _arm_watchdog(a.max_seconds, a.watchdog_probe)
    if not os.path.isfile(a.claims):
        print(f"error: no such file {a.claims}", file=sys.stderr)
        return 2
    try:
        data = json.loads(_read(a.claims))
    except json.JSONDecodeError as e:
        print(f"error: invalid JSON: {e}", file=sys.stderr)
        return 2
    base = a.base or os.path.dirname(os.path.abspath(a.claims))
    prose = None
    prose_dir = None
    if a.prose:
        if not os.path.isfile(a.prose):
            print(f"error: no such file {a.prose}", file=sys.stderr)
            return 2
        prose = _read(a.prose)
        prose_dir = os.path.dirname(os.path.abspath(a.prose))
    violations = run(data, base, prose, prose_dir)
    if violations:
        print("GATE FAILED")
        for v in violations:
            print(" -", v)
        return 1
    print("GATE PASSED: every decision rests on grounded claims")
    return 0


if __name__ == "__main__":
    sys.exit(main())
