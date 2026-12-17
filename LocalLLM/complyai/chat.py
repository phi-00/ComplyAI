"""Project chat: answers a LEONI user's question about one project (a customer's documents) from what the database
holds. Used by the app's chat page (server.py, POST /projects/<client>/chat); no CLI command.

What the model gets in one call (everything must fit in config.NUM_CTX with room for the answer):
  * system prompt: prompts.CHAT_SYSTEM (what COMPLY-AI does, its terms, how reliable alerts are) + the glossary
    entries of prompts.CHAT_TERMS that the question or the context mentions;
  * the conversation so far as real chat turns (chat_history);
  * the user message: the project's documents with counts, the items the conversation names (req / alert ids,
    IT codes: full detail), the requirements closest to the question with their IT verdicts and alerts, what the
    cited ITs are (index title, profile), matrix-level ITs of those sections, the closest passages of the customer
    documents, recent human changes, then the question.
Each part gets a share of the room (whole items only, most relevant first); room a part does not use goes to the next.
"""
import json
import re

import numpy as np

from . import config, i18n, llm, prompts

HISTORY_TURNS = 6         # last messages of the conversation (3 questions + 3 answers)
TURN_CHARS = 600          # each earlier message is shortened to this
HISTORY_CHARS = 2000      # whole history; the oldest messages go first
REQUIREMENTS = 8          # requirements closest to the question
PASSAGES = 4              # passages of the customer documents closest to the question
FOCUS_MAX = 4             # requirements / alerts / ITs named in the conversation shown in full (each)
CHARS_PER_TOKEN = 3.6     # measured 2026-11-24: 3.7 characters per qwen3 token on these prompts (PT / EN, codes)
# room shares of the parts after the project documents (always shown in full)
SHARES = (("ITEMS NAMED IN THE CONVERSATION", 0.36),
          ("REQUIREMENTS RELATED TO THE QUESTION (with their assessment against the ITs and alerts)", 0.30),
          ("ITS CITED ABOVE", 0.08), ("PASSAGES OF THE CUSTOMER DOCUMENTS", 0.22),
          ("RECENT HUMAN CHANGES", 0.04))
# alert types a question asks about by name -> all of them (up to FOCUS_MAX) shown in full; GAPs are too many: the
# ones of the related requirements are shown with them
ALERT_WORDS = ((r"conflit|conflict", ("CONFLICT",)), (r"stricter|mais exigente|mais restrit", ("IT_STRICTER",)),
               (r"contradi", ("REQ_CONTRADICTION",)),
               (r"alterad|modific|mudan|chang|novos? requisit|new requirement|removid|removed|vers[ãa]o|version",
                ("REQ_MODIFIED", "REQ_NEW", "REQ_REMOVED", "IT_UPDATED")))
VERDICTS = {"compliant": "compliant", "partial": "gap (IT covers it only in part)", "conflict": "CONFLICT",
            "stricter": "IT stricter than required", "candidate": "candidate (title match, not judged)"}
# The model writes only the answer: the sources under it (the app's drop-down) are built in code from what the answer
# cites and what the model was given (sources()), so they cannot be invented and cost no answer tokens.
SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"],
          "additionalProperties": False}
# Questions about where files are ("onde está o ficheiro", "where is the PDF", "pasta", "caminho") get a FILES ON THE
# SERVER part: the project folder's files, where each document's PDF is, the IT index spreadsheets
FILE_WORDS = re.compile(r"ficheir|\bfile|\bpdf|pasta|folder|diret[óo]ri|directory|caminho|\bpath|onde (?:est|fica|se "
                        r"encontr|guard)|where (?:is|are|can)|locali[sz]|descarreg|download|guardad|stored|excel|xlsx",
                        re.I)
_FILE_SKIP = {".git", "__pycache__", "snapshots", "node_modules", ".vs", "bin", "obj", "packages", "test",
              "judge_eval", "logs", "paragraphs", "extracted", "output"}
_file_index: dict = {"at": 0.0, "roots": (), "names": {}}

_REQ_RE = re.compile(r"\b(?:req(?:uisito|uirement)?s?\.?|requisitos?)\s*(?:n\.?\s*[ºo°]?\s*|#|id\s*)?(\d{1,6})", re.I)
_ALERT_RE = re.compile(r"\b(?:alert(?:a|as|s)?|findings?|conflit(?:o|os)|conflicts?|lacunas?|gaps?)\s*"
                       r"(?:n\.?\s*[ºo°]?\s*|#|id\s*)?(\d{1,6})\b", re.I)
_PAGE_RE = re.compile(r"\b(?:p\.|pp\.|pág\.?|pag\.|página|pagina|page)\s*(\d{1,4})\b", re.I)
_IT_RE = re.compile(r"\b(WI|IC|VA|PI|IT)\s*-?\s*(\d{4})(?:\s*-\s*(\d{2}))?(?:\s*(?:A|Anexo|Annex)\s*(\d{1,2}))?\b",
                    re.I)


# "segundo o cliente" = "according to the customer": not an ordinal when an article / pronoun follows
_ORDINALS = ((r"primeir[oa]|\bfirst\b|\b1\s*[ºo°]", 1),
             (r"\bsegund[oa](?!\s+(?:o|a|os|as|este|esta|ele|ela|eles|elas|consta)\b)|\bsecond\b|\b2\s*[ºo°]", 2),
             (r"terceir[oa]|\bthird\b|\b3\s*[ºo°]", 3), (r"quart[oa]|\bfourth\b|\b4\s*[ºo°]", 4),
             (r"quint[oa]|\bfifth\b|\b5\s*[ºo°]", 5), (r"sext[oa]|\bsixth\b|\b6\s*[ºo°]", 6),
             (r"[úu]ltim[oa]|\blast\b", -1))


def ordinal(message: str) -> int | None:
    """Position the question points at in the previous answer's list ("o segundo", "the third", "o último" = -1)."""
    text = message.lower()
    for pattern, n in _ORDINALS:
        if re.search(pattern, text):
            return n
    return None


# Words that point back at something in the previous answer. "it" only in lower case / "It": "IT" is an IT
_BACK_RE = re.compile(r"\b(?:that|this|those|these|the same|esse|essa|esses|essas|este|esta|estes|estas|isso|isto|"
                      r"desse|dessa|deste|desta|nesse|nessa|neste|nesta|dele|dela|ele|ela|mesm[oa]|referid[oa])\b",
                      re.I)


def points_back(message: str) -> bool:
    """Does the question refer to something of the previous answer ("explain that IT", "e essa?", "what does it
    cover?")?"""
    return bool(_BACK_RE.search(message) or re.search(r"\b[Ii]t\b", message) or ordinal(message) is not None)


def plain_text(text: str) -> str:
    """The app's chat box shows text as it is: Markdown the model still writes (**bold**, `code`, # headings,
    * bullets) is removed or turned into plain lines."""
    text = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: m.group(1) or m.group(2), text or "")
    text = re.sub(r"`{1,3}([^`]*)`{1,3}", r"\1", text)
    text = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", text)
    return re.sub(r"(?m)^(\s*)[*•]\s+", r"\1- ", text).strip()


def clean(value) -> str:
    return " ".join(str(value or "").replace("�", "").split())


def history_turns(raw, message: str) -> list[dict]:
    """The app's history -> chat turns {"role", "content"}. The app appends the current question to the history before
    sending it: dropped here so it is not there twice. Long messages are shortened and the oldest go first, so the
    history does not take the room of the project context; the history always starts with a question."""
    turns = [{"role": "user" if item.get("role") == "user" else "assistant", "content": clean(item.get("content"))}
             for item in raw or [] if isinstance(item, dict) and item.get("content")]
    if turns and turns[-1]["role"] == "user" and turns[-1]["content"] == clean(message):
        turns.pop()
    turns = turns[-HISTORY_TURNS:]
    for turn in turns:
        if len(turn["content"]) > TURN_CHARS:
            turn["content"] = turn["content"][:TURN_CHARS] + " […]"
    while turns and (sum(len(t["content"]) for t in turns) > HISTORY_CHARS or turns[0]["role"] == "assistant"):
        turns.pop(0)
    return turns


def take(items: list[str], limit: int) -> list[str]:
    """The first items (already sorted by relevance) that fit in `limit` characters, whole."""
    out, used = [], 0
    for item in items:
        if used + len(item) + 1 > limit:
            break
        out.append(item)
        used += len(item) + 1
    return out


def named_ids(texts: list[str]) -> tuple[list[int], list[int], list[str]]:
    """Requirement ids, alert ids and IT codes ("WI 3326-11 A3") named in the texts, first text first, in the order
    they appear, no repeats."""
    reqs, alerts, its = [], [], []
    for text in texts:
        reqs += [int(m) for m in _REQ_RE.findall(text or "")]
        alerts += [int(m) for m in _ALERT_RE.findall(text or "")]
        for kind, num, sub, annex in _IT_RE.findall(text or ""):
            kind = kind.upper()
            code = f"{kind} {num}" + (f"-{sub}" if sub else ("" if kind in ("VA", "PI") else "-11"))
            its.append(code + (f" A{int(annex)}" if annex else ""))
    return list(dict.fromkeys(reqs)), list(dict.fromkeys(alerts)), list(dict.fromkeys(its))


def _find_files(roots: tuple) -> dict:
    """file name (lower case) -> paths under `roots` (the server's files/ folder and the engine folder), refreshed every
    5 minutes; build / cache / test folders skipped."""
    import os
    import time
    if _file_index["roots"] != roots or time.time() - _file_index["at"] > 300:
        names = {}
        for root in roots:
            for folder, dirs, files in os.walk(root):
                dirs[:] = [d for d in dirs if d not in _FILE_SKIP and not d.startswith(".")]
                for name in files:
                    if name.lower().endswith((".pdf", ".xlsx", ".xls", ".xlt", ".xltx", ".ppt", ".docx")):
                        names.setdefault(name.lower(), []).append(os.path.join(folder, name))
        _file_index.update(at=time.time(), roots=roots, names=names)
    return _file_index["names"]


def _shown_path(path, base) -> str:
    """Path as shown to the user: relative to the server folder when inside it, with forward slashes."""
    from pathlib import Path
    try:
        return Path(path).resolve().relative_to(Path(base).resolve()).as_posix()
    except ValueError:
        return Path(path).as_posix()


def _file_items(store, documents, titles, project_dir, it_codes) -> list[str]:
    """FILES ON THE SERVER: where the project's PDFs, the ITs' PDFs and the IT index are."""
    from pathlib import Path
    base = Path.cwd()
    roots = tuple(str(p) for p in dict.fromkeys(
        [Path(project_dir).resolve().parent if project_dir else base / "files", config.ROOT]) if Path(p).is_dir())
    names = _find_files(roots)
    items = [f"- Server folder: {base.as_posix()} (paths below are relative to it). Customer PDFs are put in "
             f"files/<project>/ and LEONI's IT PDFs and IT index spreadsheets in files/ITs/; the server reads new or "
             f"changed files there by itself every few minutes or when the app's \"Procurar ficheiros novos\" is used. "
             f"The matrix of a document is downloaded from the app (Projects -> Descarregar matriz)."]
    if project_dir and Path(project_dir).is_dir():
        files = sorted(p.name for p in Path(project_dir).iterdir() if p.is_file() and p.suffix.lower() == ".pdf")
        items.append(f"- Project folder {_shown_path(project_dir, base)}/: "
                     + (", ".join(files[:15]) if files else "no PDF files"))
    for d in documents:
        found = names.get(str(d["source_file"] or "").lower(), [])
        items.append(f"- doc {d['id']} ({titles.get(d['id'])}): original file {clean(d['source_file'])}"
                     + (f" at {', '.join(_shown_path(p, base) for p in found[:2])}" if found else
                        " (not found under that name on the server; see the project folder)"))
    for code in it_codes:
        code, doc, cat = _it_lookup(store, code)
        if doc:
            src = store.one("SELECT source_file FROM documents WHERE id=?", (doc["id"],))["source_file"]
            found = names.get(str(src or "").lower(), [])
            items.append(f"- IT {code}: file {clean(src)}"
                         + (f" at {', '.join(_shown_path(p, base) for p in found[:2])}" if found else
                            " (file not found on the server; its text is in the database)"))
        else:
            items.append(f"- IT {code}: NO file on the server (LEONI has not provided it; only its title is in the "
                         f"index)")
    index = [p for n, ps in names.items() if "indice" in n and n.endswith((".xlsx", ".xls")) for p in ps]
    if index:
        items.append("- LEONI's IT index (titles of all ITs): " + ", ".join(_shown_path(p, base) for p in index[:3]))
    return items


def file_roots(project_dir=None) -> tuple:
    """Folders searched for files on the server: the projects folder (files/) and the engine folder."""
    from pathlib import Path
    base = Path(project_dir).resolve().parent if project_dir else Path.cwd() / "files"
    return tuple(str(p) for p in dict.fromkeys([base, config.ROOT]) if Path(p).is_dir())


def doc_file(store, doc, project_dir=None) -> str:
    """Full path on the server of a customer document's PDF ("" = not found). The server's folder scan records which
    file gave which document (table scanned_files, server.py): that comes first, as a file may be stored under another
    name than the one it was read from; else the file name is looked up, files of this project first."""
    from pathlib import Path
    if doc is None:
        return ""
    try:
        row = store.one("SELECT project, path FROM scanned_files WHERE doc_id=? ORDER BY scanned_at DESC", (doc["id"],))
    except Exception:  # no scan yet
        row = None
    if row and project_dir:
        path = Path(project_dir).resolve().parent / row["project"] / row["path"]
        if path.is_file():
            return str(path)
    found = _find_files(file_roots(project_dir)).get(str(doc["source_file"] or "").lower(), [])
    if project_dir:
        found = sorted(found, key=lambda p: not str(Path(p).resolve()).startswith(str(Path(project_dir).resolve())))
    return str(Path(found[0]).resolve()) if found else ""


def it_file(store, code: str, project_dir=None) -> str:
    """Full path on the server of an IT's PDF ("" = LEONI has not provided its file: only its title is known)."""
    from pathlib import Path
    _, doc, _ = _it_lookup(store, code)
    if not doc:
        return ""
    src = store.one("SELECT source_file FROM documents WHERE id=?", (doc["id"],))["source_file"]
    found = _find_files(file_roots(project_dir)).get(str(src or "").lower(), [])
    return str(Path(found[0]).resolve()) if found else ""


def file_mentions(store, texts, project_dir=None) -> dict:
    """{IT code exactly as written in the texts: full path or ""}, for the app's hover. The app finds the same codes
    with the same pattern (_IT_RE), so the key is the matched text with its spaces collapsed."""
    out = {}
    for text in texts:
        for m in _IT_RE.finditer(str(text or "")):
            key = " ".join(m.group(0).split())
            if key not in out:
                kind, num, sub, annex = m.groups()
                kind = kind.upper()
                code = f"{kind} {num}" + (f"-{sub}" if sub else ("" if kind in ("VA", "PI") else "-11")) \
                    + (f" A{int(annex)}" if annex else "")
                out[key] = it_file(store, code, project_dir)
    return out


def _it_lookup(store, code: str):
    """IT code as written by the user -> (code as stored, document row or None, index row or None). "IT 3326-11"
    tries WI and IC; an annex without its own document falls back to the base IT."""
    kinds = ("WI", "IC") if code.startswith("IT ") else (code.split()[0],)
    rest = code.split(" ", 1)[1]
    for kind in kinds:
        cand = f"{kind} {rest}"
        doc = store.one("SELECT id, code, title, meta_json FROM documents WHERE kind='IT' AND code=? "
                        "AND status='active' ORDER BY id DESC", (cand,))
        base = cand.split(" A")[0] if re.search(r" A\d+$", cand) else cand
        cat = store.one("SELECT code, kind, title, process, iso_clause FROM it_catalog WHERE code IN (?, ?)",
                        (cand, base))
        if doc or cat:
            return cand, doc, cat
    return code, None, None


def _profile(doc) -> dict:
    try:
        return (json.loads(doc["meta_json"] or "{}") or {}).get("profile") or {}
    except (TypeError, ValueError):
        return {}


def _it_line(store, code: str, project_marks: str, args: tuple, full: bool, view=None, titles=None) -> str:
    """One line describing an IT for the chat prompt: title, process / ISO clause, whether its text is loaded and, if `full`, its profile."""
    code, doc, cat = _it_lookup(store, code)
    if view is not None:
        doc, cat = view.row("documents", doc), view.row("it_catalog", cat, key="code")
    title = clean(doc["title"] if doc else (cat["title"] if cat else ""))
    parts = [f"- IT {code}: {title or 'not in the IT index'}"]
    if cat:
        parts.append(f"process {clean(cat['process'])}, ISO clause {clean(cat['iso_clause'])}")
    parts.append("full text loaded" if doc else "only its title is known (text not loaded)")
    line = "; ".join(parts)
    if full:
        prof = _profile(doc) if doc else {}
        if view is not None and doc:
            prof = view.profile(doc["id"], prof)
        for key in ("purpose", "applies_to", "out_of_scope"):
            if prof.get(key):
                line += f"\n    {key.replace('_', ' ')}: {clean(prof[key])[:220]}"
        # per document: the app shows one document's alerts at a time, so the answer must say which document
        counts = store.q(f"SELECT doc_id, type, COUNT(*) AS n FROM findings WHERE it_code=? "
                         f"AND doc_id IN ({project_marks}) GROUP BY doc_id, type ORDER BY doc_id", (code, *args))
        by_doc = {}
        for r in counts:
            by_doc.setdefault(r["doc_id"], []).append(f"{r['type']} {r['n']}")
        line += "\n    alerts in this project: " + ("; ".join(
            f"document \"{(titles or {}).get(d, d)}\": {', '.join(c)}" for d, c in by_doc.items()) or "none")
        reqs = store.q(f"SELECT l.req_id, l.verdict FROM req_it_links l JOIN requirements r ON r.id=l.req_id "
                       f"WHERE l.it_code=? AND r.doc_id IN ({project_marks}) AND r.status='active' "
                       f"AND l.verdict IN ('compliant', 'partial', 'conflict', 'stricter') ORDER BY l.score DESC "
                       f"LIMIT 12", (code, *args))
        if reqs:
            line += "\n    requirements judged against it: " + ", ".join(f"req {r['req_id']} ({r['verdict']})"
                                                                         for r in reqs)
    return line


def _requirement_item(store, row, titles: dict, links: list, findings: list, full: bool, label: str = "",
                      view=None) -> str:
    """Chat-prompt entry for one requirement: id, document, page, section, wording, and its IT verdicts and alerts."""
    section = view.section(row["doc_id"], row["section"]) if view is not None else row["section"]
    lines = [f"- {label}[req {row['id']} | {titles.get(row['doc_id'], row['doc_id'])} | p.{row['page']} | "
             f"{clean(section)[:80]}] {clean(row['statement'])}"]
    if full and row["quote"]:
        lines.append(f"    {'customer text' if view is not None else 'original text'}: \"{clean(row['quote'])[:400]}\"")
    for link in links[:3 if not full else 5]:
        lines.append(f"    IT {link['it_code']}: {VERDICTS.get(link['verdict'], link['verdict'])}. "
                     f"{clean(link['explanation'])[:220 if not full else 400]}"
                     + (f" | action: {clean(link['action'])[:160]}" if link["action"] else "")
                     + (f" | IT text: \"{clean(link['evidence'])[:200]}\"" if full and link["evidence"] else ""))
    if not links:
        lines.append("    (no loaded IT was judged related to this requirement)")
    for f in findings[:3]:
        lines.append(f"    ALERT {f['id']} (document \"{titles.get(row['doc_id'], row['doc_id'])}\"; {f['type']}, "
                     f"{f['severity']}, IT {f['it_code'] or '-'}, status "
                     f"{f['status']}): {clean(f['title'])[:160]}")
    return "\n".join(lines)


def _per_document_lines(documents, titles, totals, counts, pt: bool) -> list[str]:
    """One "- title: n alerts (GAP n, CONFLICT n)" line per project document."""
    word = "alertas" if pt else "alerts"
    return [f"- {titles[d['id']]}: {totals.get(d['id'], 0)} {word}"
            + (f" ({', '.join(counts[d['id']])})" if counts.get(d["id"]) else "") for d in documents]


def _with_per_document_counts(text: str, documents, titles, totals, counts, pt: bool) -> str:
    """A count answer must say which document the alerts belong to (the app shows one document at a time): when the
    model's answer leaves a document's title out, the per-document counts are added under it."""
    if len(documents) < 2 or all(titles[d["id"]].lower() in text.lower() for d in documents):
        return text
    head = ("Por documento (a app mostra os alertas do documento escolhido em \"Titulo\"):" if pt else
            "Per document (the app shows the alerts of the document chosen in \"Title\"):")
    return text.rstrip() + "\n\n" + head + "\n" + "\n".join(_per_document_lines(documents, titles, totals, counts, pt))


def _seen_count_answer(seen, documents, titles, totals, counts, pt: bool) -> str:
    """Answer to "I only see about N alerts" when N matches one document's count, written in code."""
    doc_id, n = seen
    title, total = titles[doc_id], sum(totals.values())
    lines = "\n".join(_per_document_lines(documents, titles, totals, counts, pt))
    if pt:
        return (f"Os cerca de {n} alertas que vê são os do documento \"{title}\" ({totals[doc_id]} alertas). A app "
                f"mostra os alertas de um documento de cada vez, o escolhido na lista \"Titulo\" no topo; o projeto "
                f"tem {total} alertas no total:\n{lines}\n\nPara ver os alertas de outro documento, escolha-o na "
                f"lista \"Titulo\".")
    return (f"The roughly {n} alerts you see are those of the document \"{title}\" ({totals[doc_id]} alerts). The app "
            f"shows the alerts of one document at a time, the one chosen in the \"Title\" list at the top; the project "
            f"has {total} alerts in all:\n{lines}\n\nTo see another document's alerts, choose it in the \"Title\" list.")


SOURCES_MAX = 8


def sources(store, text: str, documents: list, titles: dict, project_dir=None, view=None) -> list[dict]:
    """The sources the app shows under an answer (a drop-down), built in code, not by the model: first what the answer
    cites (requirement ids, alert ids, IT codes) and exists in this project, then the project's documents and pages it
    names. Only those: the passages the model was given are background, not where the answer came from (2026-11-29:
    "What day is it?" listed 5 unrelated pages), so an answer that cites nothing has no sources. Each: {"label",
    "path" (full path of the file on the server, "" = none), "cited"}."""
    pt = view is not None and view.lang == "pt"
    docs = {d["id"]: d for d in documents}
    out, seen = [], set()
    covered = set()  # (doc_id, page) and doc_id already shown by a requirement / alert / page source

    def add(key, label, path, cited, doc_id=None, page=None):
        if key not in seen and len(out) < SOURCES_MAX:
            seen.add(key)
            out.append({"label": label, "path": path or "", "cited": cited})
            if doc_id is not None:
                covered.update({doc_id, (doc_id, page)})

    def doc_label(doc_id, page, req_id=None):
        return f"{titles.get(doc_id, doc_id)} — p. {page}" + (f" ({'requisito' if pt else 'req'} {req_id})"
                                                              if req_id else "")

    reqs, alerts, its = named_ids([text])
    for rid in reqs:
        row = store.one("SELECT id, doc_id, page FROM requirements WHERE id=?", (rid,))
        if row and row["doc_id"] in docs:
            add(("req", rid), doc_label(row["doc_id"], row["page"], rid),
                doc_file(store, docs[row["doc_id"]], project_dir), True, row["doc_id"], row["page"])
    for aid in alerts:
        row = store.one("SELECT f.id, f.type, f.it_code, f.doc_id, r.page FROM findings f LEFT JOIN requirements r "
                        "ON r.id=f.req_id WHERE f.id=?", (aid,))
        if row and row["doc_id"] in docs:
            add(("alert", aid), f"{'Alerta' if pt else 'Alert'} {aid} ({row['type']}, IT {row['it_code'] or '-'}) — "
                                f"{titles.get(row['doc_id'])}" + (f", p. {row['page']}" if row["page"] else ""),
                doc_file(store, docs[row["doc_id"]], project_dir), True, row["doc_id"], row["page"])
    for code in its:
        code, doc, cat = _it_lookup(store, code)
        if doc or cat:
            row = view.row("documents", doc) if view is not None and doc else doc
            title = clean(row["title"] if row else cat["title"])
            add(("it", code), f"IT {code} — {title}"[:140], it_file(store, code, project_dir), True)

    # Customer documents the answer names (title, code or file name) and the pages it cites ("p. 50", "página 12"),
    # also without a req id: a summary of a document cites none (2026-12-17: such answers had no sources at all).
    # An answer that names no document still has none.
    low = text.lower()
    named = [i for i, d in docs.items()
             if any(len(n) >= 6 and n.lower() in low
                    for n in (clean(titles.get(i)), clean(d["code"]), clean(d["source_file"]),
                              clean(str(d["source_file"] or "").rsplit(".", 1)[0])))]
    pages = list(dict.fromkeys(int(p) for p in _PAGE_RE.findall(text)))
    page_docs = named or (list(docs) if len(docs) == 1 else [])
    for doc_id in page_docs:
        for page in pages:
            if (doc_id, page) not in covered and \
                    store.one("SELECT 1 FROM chunks WHERE doc_id=? AND page=? LIMIT 1", (doc_id, page)):
                add(("page", doc_id, page), doc_label(doc_id, page), doc_file(store, docs[doc_id], project_dir), True,
                    doc_id, page)
    for doc_id in named:
        if doc_id not in covered:
            add(("doc", doc_id), titles.get(doc_id, str(doc_id)), doc_file(store, docs[doc_id], project_dir), True,
                doc_id)
    return out


def answer(store, client: str, documents: list, message: str, raw_history=None, return_prompt=False,
           project_dir=None, lang=None) -> dict:
    """One chat answer for `message` about the project whose customer documents are `documents` (rows of the
    documents table, newest first); project_dir = the project's folder on the server (files/<project>), for questions
    about where files are. lang = "en" / "pt" (the app's language mode): the model gets the project data in that
    language (stored translations, complyai/i18n.py) and answers in it; None = the language of the question.
    Returns {"answer", "sources": [{"label", "path", "cited"}], "file_paths": {IT code as written: path}} (+ "prompt"
    with return_prompt, for tests)."""
    view = i18n.View(store, lang) if lang else None

    def tr(table, rows, key="id"):
        return view.rows(table, rows, key=key) if view is not None else list(rows)

    documents = tr("documents", list(documents)[:20])
    doc_ids = tuple(d["id"] for d in documents)
    marks = ", ".join("?" for _ in doc_ids)
    titles = {d["id"]: (clean(d["source_file"]) if "�" in str(d["title"] or "")
                        else clean(d["title"] or d["source_file"])) or str(d["id"]) for d in documents}
    history = history_turns(raw_history, message)

    # Search with the question, and for follow-ups ("and for John Deere?", "the second one") also with the question
    # plus the two previous questions; each passage / requirement counts with the better of the two similarities
    previous = [t["content"] for t in history if t["role"] == "user"][-2:]
    queries = [message] + ([" ".join(previous + [message])] if previous else [])
    try:
        query_embs = llm.embed(queries)
    except Exception:  # embedding server down: fall back to document order
        query_embs = None

    def ranked(rows, top):
        if query_embs is None:
            return list(rows)[:top]
        rows = [r for r in rows if r["emb"] is not None]
        if not rows:
            return []
        scores = (np.vstack([np.frombuffer(r["emb"], dtype=np.float32) for r in rows]) @ query_embs.T).max(axis=1)
        return [rows[i] for i in np.argsort(scores)[::-1][:top]]

    def links_and_findings(req_ids):
        """Fetch the IT links and alerts of the given requirement ids (translated through the view) as {req_id: [...]} dicts."""
        links, finds = {}, {}
        if req_ids:
            m = ", ".join("?" for _ in req_ids)
            for r in tr("req_it_links", store.q(
                    f"SELECT id, req_id, it_code, verdict, explanation, action, evidence FROM req_it_links "
                    f"WHERE req_id IN ({m}) AND verdict IN ('compliant', 'partial', 'conflict', 'stricter') "
                    f"ORDER BY score DESC", tuple(req_ids))):
                links.setdefault(r["req_id"], []).append(r)
            for r in tr("findings", store.q(
                    f"SELECT id, req_id, type, severity, it_code, title, detail, action, status FROM findings "
                    f"WHERE req_id IN ({m}) ORDER BY id", tuple(req_ids))):
                finds.setdefault(r["req_id"], []).append(r)
        return links, finds

    req_cols = "id, doc_id, page, section, statement, quote, emb"
    # 1. documents of the project, with counts (answers "how many conflicts are there?")
    req_counts = {r["doc_id"]: r["n"] for r in store.q(
        f"SELECT doc_id, COUNT(*) AS n FROM requirements WHERE doc_id IN ({marks}) AND status='active' GROUP BY doc_id",
        doc_ids)}
    alert_counts, alert_totals = {}, {}
    for r in store.q(f"SELECT doc_id, type, COUNT(*) AS n FROM findings WHERE doc_id IN ({marks}) "
                     f"GROUP BY doc_id, type", doc_ids):
        alert_counts.setdefault(r["doc_id"], []).append(f"{r['type']} {r['n']}")
        alert_totals[r["doc_id"]] = alert_totals.get(r["doc_id"], 0) + r["n"]
    its_loaded = store.one("SELECT COUNT(*) AS n FROM documents WHERE kind='IT' AND status='active'")["n"]
    its_indexed = store.one("SELECT COUNT(*) AS n FROM it_catalog")["n"]
    doc_items = [f"- [doc {d['id']}] {titles[d['id']]}; customer {clean(d['client']) or 'not stated'}; code "
                 f"{clean(d['code'])}; version {clean(d['version'])}; {req_counts.get(d['id'], 0)} requirements; alerts: "
                 f"{', '.join(alert_counts.get(d['id'], [])) or 'none'}" for d in documents]
    doc_items.append(f"- ITs loaded with full text: {its_loaded} documents (ITs and annexes) of the {its_indexed} ITs "
                     f"in LEONI's index")

    total_alerts = {}
    for r in store.q(f"SELECT type, COUNT(*) AS n FROM findings WHERE doc_id IN ({marks}) GROUP BY type", doc_ids):
        total_alerts[r["type"]] = r["n"]
    customers = list(dict.fromkeys(clean(d["client"]) for d in documents if clean(d["client"])))
    doc_items.insert(0, f"- WHOLE PROJECT \"{client}\" (the project's name in the app = its folder on the server): "
                        f"customer documents of {', '.join(customers) or 'customers not stated'}; "
                        f"{len(documents)} documents, {sum(req_counts.values())} requirements, "
                        f"{sum(total_alerts.values())} alerts ("
                        + (", ".join(f"{t} {n}" for t, n in sorted(total_alerts.items())) or "none") + ")")

    # 2. items the conversation names. In full: what the question names (ids, IT codes, alert types like
    # "conflicts"). Short and numbered: the requirements / alerts the previous answer listed, so "the second one"
    # can be resolved. IT codes of earlier questions stay in focus too.
    now_reqs, now_alerts, now_its = named_ids([message])
    last_answer = history[-1]["content"] if history and history[-1]["role"] == "assistant" else ""
    prev_reqs, prev_alerts, _ = named_ids([last_answer])
    # "the second one": resolved here (the 8B model often picks another item of the list); that item goes first, in
    # full, with a note saying which one the user means
    pos = ordinal(message) if (prev_reqs or prev_alerts) and not (now_reqs or now_alerts) else None
    meant = None
    if pos is not None:
        listed = prev_reqs or prev_alerts
        if -len(listed) <= (pos - 1 if pos > 0 else pos) < len(listed):
            meant = listed[pos - 1 if pos > 0 else pos]
            (now_reqs if prev_reqs else now_alerts).append(meant)
    # "explain that IT" / "e essa IT?": the IT is in the previous ANSWER, not in a question (2026-11-29: after "pick one
    # IT" -> "IT WI 3326-11 A3", "Explain that IT" got no IT detail and described the project). A question that names
    # no IT itself but points back takes the ITs of the previous answer, before those of earlier questions.
    prev_its = named_ids([last_answer])[2] if not now_its and points_back(message) else []
    its_named = list(dict.fromkeys(now_its + prev_its + named_ids([t["content"] for t in reversed(history)
                                                                   if t["role"] == "user"])[2]))[:FOCUS_MAX]
    alert_cols = "id, doc_id, req_id, type, severity, it_code, title, detail, action, status"
    alerts = []
    if now_alerts or prev_alerts:
        ids = list(dict.fromkeys(now_alerts + (prev_alerts if not now_alerts else [])))[:FOCUS_MAX]
        m = ", ".join("?" for _ in ids)
        rows = {r["id"]: r for r in store.q(f"SELECT {alert_cols} FROM findings WHERE id IN ({m}) "
                                            f"AND doc_id IN ({marks})", (*ids, *doc_ids))}
        alerts += tr("findings", [rows[i] for i in ids if i in rows])
    none_found = []   # the question asks about a kind of alert the project has none of: say so (else the model invents)
    for pattern, types in ALERT_WORDS:
        if re.search(pattern, message.lower()):
            m = ", ".join("?" for _ in types)
            found = store.q(f"SELECT {alert_cols} FROM findings WHERE type IN ({m}) AND doc_id IN ({marks}) "
                            f"ORDER BY id DESC LIMIT {FOCUS_MAX}", (*types, *doc_ids))
            alerts += tr("findings", found)
            if not found:
                none_found.append("/".join(types))
    alerts = list({a["id"]: a for a in alerts}.values())[:FOCUS_MAX]
    focus_items, focus_reqs, cited_its = [], [], []
    for types in none_found:
        focus_items.append(f"- FACT: this project has NO {types} alerts.")
    # "how many alerts?": the per-document split, ready to use (2026-12-17: the model gave only the project total and
    # cited "PROJECT DOCUMENTS"; the app shows one document's alerts at a time, so the split is what the user needs)
    count_question = bool(re.search(r"quant|how many|n[úu]mero de|number of|total", message, re.I) and
                          re.search(r"alert|conflit|conflict|lacuna|gap|finding", message, re.I))
    seen_answer = None  # "I only see ~20": answered in code (the 8B model ignored the FACT below and contradicted it)
    if count_question:
        per_doc = "; ".join(f"\"{titles[d['id']]}\": {alert_totals.get(d['id'], 0)} "
                            f"({', '.join(alert_counts.get(d['id'], [])) or 'none'})" for d in documents)
        focus_items.append(f"- FACT: alerts per document (give these with the total of "
                           f"{sum(alert_totals.values())}): {per_doc}.")
    # "I only see about 20 alerts": the app shows one document's alerts at a time (the "Titulo" drop-down); say which
    # document has about that many (2026-12-17: the model told the user their 20 was wrong; it was CABLAGEM's 18)
    seen = re.search(r"\b(\d{1,5})\b[^.?!]{0,40}\b(?:alert|conflit|conflict|lacuna|gap|finding)", message, re.I) \
        if len(documents) > 1 else None
    if seen and alert_totals:
        n = int(seen.group(1))
        near_doc = min(alert_totals, key=lambda d: abs(alert_totals[d] - n))
        if abs(alert_totals[near_doc] - n) <= max(3, n // 4):
            if re.search(r"\bv(?:ejo|ê|emos|er)\b|aparec|mostr|\bs[óo]\b|apenas|\bsee\b|\bseeing\b|\bshow|\bonly\b",
                         message, re.I):
                seen_answer = (near_doc, n)
            focus_items.append(
                f"- FACT: the user's {n} matches the document \"{titles.get(near_doc, near_doc)}\" "
                f"({alert_totals[near_doc]} alerts). The app shows the alerts of one document at a time, the one chosen "
                f"in the \"Titulo\" drop-down; the other documents' alerts appear when another document is chosen there.")
    if any("REQ_MODIFIED" in t for t in none_found):
        older = store.one(f"SELECT COUNT(*) AS n FROM documents WHERE kind='CSR' AND superseded_by IN ({marks})",
                          doc_ids)["n"]
        focus_items.append(f"- FACT: {older} older versions of these documents are stored, so no requirement changes "
                           f"between versions were detected" if not older else
                           f"- FACT: {older} older versions are stored; no requirement changes were found between them")
    if meant is not None:
        focus_items.append(f"- NOTE: the user's \"{message[:60]}\" means item {pos if pos > 0 else 'last'} of your "
                           f"previous answer = {'req' if prev_reqs else 'alert'} {meant}. Answer about that one.")
    for f in alerts:
        req = store.one("SELECT doc_id, page FROM requirements WHERE id=?", (f["req_id"],)) if f["req_id"] else None
        where = f", requirement req {f['req_id']} page {req['page']}" if req else ""
        focus_items.append(f"- ALERT {f['id']} (document \"{titles.get(f['doc_id'], f['doc_id'])}\"; {f['type']}, "
                           f"{f['severity']}, IT {f['it_code'] or '-'}, status "
                           f"{f['status']}{where}): {clean(f['title'])}\n    detail: {clean(f['detail'])[:700]}"
                           + (f"\n    action: {clean(f['action'])[:250]}" if f["action"] else ""))
        if f["it_code"]:
            cited_its.append(f["it_code"])
    full_ids = list(dict.fromkeys(now_reqs + [a["req_id"] for a in alerts if a["req_id"]]))[:FOCUS_MAX]
    short_ids = [i for i in prev_reqs if i not in full_ids][:8]
    if full_ids or short_ids:
        ids = full_ids + short_ids
        m = ", ".join("?" for _ in ids)
        rows = {r["id"]: r for r in tr("requirements", store.q(f"SELECT {req_cols} FROM requirements WHERE id IN "
                                                               f"({m}) AND doc_id IN ({marks})", (*ids, *doc_ids)))}
        focus_reqs = [rows[i] for i in ids if i in rows]
        links, finds = links_and_findings([r["id"] for r in focus_reqs])
        for r in focus_reqs:
            full = r["id"] in full_ids
            label = "" if full else f"(item {prev_reqs.index(r['id']) + 1} of your previous answer) "
            focus_items.append(_requirement_item(store, r, titles, links.get(r["id"], []), finds.get(r["id"], []),
                                                 full, label, view))
            cited_its += [lk["it_code"] for lk in links.get(r["id"], [])]
    for code in its_named:
        focus_items.append(_it_line(store, code, marks, doc_ids, full=True, view=view, titles=titles))
    it_named = its_named

    # 3. requirements closest to the question (not already shown in full)
    shown = {r["id"] for r in focus_reqs}
    near = [r for r in ranked(store.q(f"SELECT {req_cols} FROM requirements WHERE doc_id IN ({marks}) "
                                      f"AND status='active' ORDER BY doc_id, page, id", doc_ids),
                              REQUIREMENTS + len(shown)) if r["id"] not in shown][:REQUIREMENTS]
    near = tr("requirements", near)
    links, finds = links_and_findings([r["id"] for r in near])
    req_items = []
    for r in near:
        req_items.append(_requirement_item(store, r, titles, links.get(r["id"], []), finds.get(r["id"], []), False,
                                           view=view))
        cited_its += [lk["it_code"] for lk in links.get(r["id"], [])[:3]]

    # 4. what the cited ITs are, and the ITs LEONI's matrix row of those sections lists (section level)
    named_set = set(it_named[:FOCUS_MAX])
    it_items = [_it_line(store, c, marks, doc_ids, full=False, view=view)
                for c in dict.fromkeys(cited_its) if c not in named_set][:10]
    sections = list(dict.fromkeys((r["doc_id"], r["section"]) for r in focus_reqs + near))[:4]

    def shown_section(doc_id, section):
        return view.section(doc_id, section) if view is not None else section

    for doc_id, section in sections:
        rows = store.q("SELECT it_code FROM section_its WHERE doc_id=? AND section=?", (doc_id, section))
        if rows:
            it_items.append(f"- matrix, section \"{clean(shown_section(doc_id, section))[:60]}\" of doc {doc_id}: "
                            + ", ".join(r["it_code"] for r in rows))

    # 5. passages of the customer documents closest to the question
    passage_items = []
    for r in tr("chunks", ranked(store.q(f"SELECT id, doc_id, page, section, text, emb FROM chunks WHERE doc_id IN "
                                         f"({marks}) ORDER BY doc_id, idx", doc_ids), PASSAGES)):
        text = clean(r["text"])
        if text:
            passage_items.append(f"[{titles.get(r['doc_id'])} | page {r['page']} | "
                                 f"{clean(shown_section(r['doc_id'], r['section']))[:80]}]\n{text[:700]}")

    # 6. recent human changes (table created by server.py)
    try:
        changes = store.q(f"SELECT change_type, item_id, changes_json, updated_at, updated_by FROM document_changes "
                          f"WHERE doc_id IN ({marks}) ORDER BY id DESC LIMIT 5", doc_ids)
    except Exception:
        changes = []
    change_items = [f"- [{r['change_type']} | item {r['item_id']} | by {r['updated_by']} | {r['updated_at']}] "
                    f"{clean(r['changes_json'])[:200]}" for r in changes]

    # system prompt: background + the glossary terms the question / context / history mention
    parts = (focus_items, req_items, it_items, passage_items, change_items)
    docs_block = "PROJECT DOCUMENTS:\n" + "\n".join(doc_items)
    if FILE_WORDS.search(message):
        # ITs whose file may be meant: named in the question / earlier questions, in the previous answer ("the IT of
        # that conflict"), of the alerts shown
        file_its = list(dict.fromkeys(its_named + named_ids([last_answer])[2]
                                      + [a["it_code"] for a in alerts if a["it_code"]]))[:6]
        docs_block += "\n\nFILES ON THE SERVER:\n" + "\n".join(
            _file_items(store, documents, titles, project_dir, file_its))
    seen_text = " ".join([message, *(t["content"] for t in history), *focus_items, *req_items[:4]]).lower()
    terms = [text for pattern, text in prompts.CHAT_TERMS.items() if re.search(pattern, seen_text)]
    system = (prompts.chat_system(view.lang) if view is not None else prompts.CHAT_SYSTEM) \
        + ("\n\nMORE TERMS:\n" + "\n".join(f"- {t}" for t in terms) if terms else "")

    # room: the whole call (system + grounding + history + message) must leave CHAT_MAX_TOKENS for the answer
    question = f"QUESTION:\n{message[:1500]}"
    room = int((config.NUM_CTX - config.CHAT_MAX_TOKENS - 150) * CHARS_PER_TOKEN)
    budget = room - len(system) - len(prompts.GROUNDING) - sum(len(t["content"]) + 20 for t in history) \
        - len(question) - len(docs_block) - 300
    blocks, carry = [docs_block], 0
    for (heading, share), items in zip(SHARES, parts):
        limit = int(budget * share) + carry  # room a part does not use goes to the next
        chosen = take(items, limit)
        carry = limit - sum(len(i) + 1 for i in chosen)
        if chosen:
            blocks.append(f"{heading}:\n" + "\n".join(chosen))
    user = f"Project: {client}\n\n" + "\n\n".join(blocks) + f"\n\n{question}"
    result = llm.chat_json(system, user, SCHEMA, max_tokens=config.CHAT_MAX_TOKENS, interactive=True, history=history)
    text = plain_text(result.get("answer", ""))
    pt = view is None or view.lang != "en"
    if seen_answer:
        text = _seen_count_answer(seen_answer, documents, titles, alert_totals, alert_counts, pt)
    elif count_question:
        text = _with_per_document_counts(text, documents, titles, alert_totals, alert_counts, pt)
    result = {"answer": text, "sources": sources(store, text, documents, titles, project_dir, view),
              "file_paths": file_mentions(store, [text], project_dir)}
    if return_prompt:
        result["prompt"] = {"system": system, "history": history, "user": user}
    return result
