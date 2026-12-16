"""Fast deterministic tests of the rule-based helpers (no LLM, < 1 s). The parser on the real PDFs is tested by
tests/test_parser.py.

    python tests/test_units.py
"""
import sys
from pathlib import Path

from openpyxl import Workbook

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.stdout.reconfigure(encoding="utf-8")

from complyai import chat as ch  # noqa: E402
from complyai import customers as cu  # noqa: E402
from complyai import engine as e  # noqa: E402
from complyai import export as ex  # noqa: E402
from complyai import parser as p  # noqa: E402
from complyai import rerank as r  # noqa: E402


def _compact_matrix():
    ws = Workbook().active
    ws["A1"] = "title"
    ws.merge_cells("B5:G5")
    ws["A8"] = "columns"
    ws["A9"] = "data"
    ex._compact_matrix_sheet(ws)
    return ws["A1"].value, ws["A2"].value, len(ws.merged_cells.ranges)


def _bilingual():
    """English / Portuguese mode (complyai/i18n.py) on an in-memory DB with a stubbed LLM: which texts are sent, the
    number check, markers, what View shows (fresh / stale translations), resumability."""
    from complyai import i18n, llm
    from complyai.store import Store
    st = Store(":memory:")
    doc = st.insert("documents", kind="CSR", code="X", title="Supplier Quality Manual", status="active")
    req = st.insert("requirements", doc_id=doc, statement="The supplier shall keep records for 15 years.",
                    quote="Os registos devem ser mantidos durante 15 anos.", status="active")
    st.insert("req_it_links", req_id=req, it_code="WI 1", source="text", verdict="partial",
              explanation="The IT keeps records for 10 years only.", action="The IT must be updated to keep 15 years.",
              evidence="[not verbatim] Os registos são mantidos 10 anos.")
    st.insert("it_catalog", code="WI 3164-11", title="Formação")
    st.commit()
    sent = []

    def fake(system, user, schema, **kw):
        texts = [line.split("] ", 1)[1] for line in user.splitlines() if line.startswith("[")]
        to_pt = "into European Portuguese" in system
        sent.append((("pt" if to_pt else "en"), texts, kw.get("grounding")))
        # a translation that drops the number of the first text in a batch of 2+, to test the redo-alone path
        out = [("PT:" if to_pt else "EN:") + t for t in texts]
        if len(texts) > 1 and "15" in texts[0]:
            out[0] = out[0].replace("15", "")
        return {"translations": out}

    real, llm.chat_json = llm.chat_json, fake
    try:
        jobs_before = sorted((j[0], j[2], j[3]) for j in i18n.jobs(st))
        res = i18n.translate(st, headings=False)
        again = i18n.translate(st, headings=False)
    finally:
        llm.chat_json = real
    pt, en = i18n.View(st, "pt"), i18n.View(st, "en")
    r_pt = pt.row("requirements", st.one("SELECT * FROM requirements"))
    l_pt = pt.row("req_it_links", st.one("SELECT * FROM req_it_links"))
    r_en = en.row("requirements", st.one("SELECT * FROM requirements"))
    l_en = en.row("req_it_links", st.one("SELECT * FROM req_it_links"))
    ok_flags = sorted(r["ok"] for r in st.q("SELECT ok FROM translations"))
    st.db.execute("UPDATE translations SET ok=0 WHERE tbl='requirements' AND col='quote'")
    bad_numbers = (i18n.View(st, "en").row("requirements", st.one("SELECT * FROM requirements"))["quote"],
                   [(j[0], j[2]) for j in i18n.jobs(st)])
    st.db.execute("UPDATE requirements SET statement='The supplier shall keep records for 20 years.'")
    stale = pt.row("requirements", st.one("SELECT * FROM requirements"))["statement"]
    return {"jobs": jobs_before, "texts": res["texts"], "again": again["texts"],
            "grounding": {g == i18n.prompts.BILINGUAL_GROUNDING for _, _, g in sent},
            "pt statement": r_pt["statement"], "en quote": r_en["quote"], "pt quote (already pt)": r_pt["quote"],
            "pt evidence": l_pt["evidence"], "pt action": pt.action(l_pt["action"]), "stale": stale,
            "en evidence": l_en["evidence"], "en action": en.action(l_en["action"]), "bad numbers": bad_numbers,
            "catalog en": en.row("it_catalog", st.one("SELECT * FROM it_catalog"), key="code")["title"],
            "ok flags": ok_flags}


def _perm(statement: str) -> bool:
    return e._permissive({"statement": statement})


def _window(customer="", path=None, it_code="WI X"):
    import json
    return {"customer": customer, "path": json.dumps(path or []), "it_code": it_code}


def _toc(*lines):
    return [(t.key, t.level) for t in p._toc_entries([p.Line(2, x, 100 + 15 * i, 500, 112 + 15 * i, s, 11, False)
                                                      for i, (x, s) in enumerate(lines)])]


def _magnet(weight: float):
    """Candidates of requirement 0 (engine._candidates): a generic IT window close to every requirement vs a specific
    one close to requirement 0 only; plus a short generic rule, a short rule with a number and a long rule."""
    import numpy as np
    from complyai.store import to_blob
    unit = lambda v: np.array(v, dtype=np.float32) / np.linalg.norm(v)  # noqa: E731
    R = np.eye(3, 4, dtype=np.float32)                       # three requirements on three different topics
    generic, specific = unit([0.8, 0.42, 0.42, 0]), unit([0.78, 0, 0, 0.6258])
    chunks = [{"it_code": "WI A", "id": 1, "text": "generic window", "emb": to_blob(generic)},
              {"it_code": "WI B", "id": 2, "text": "specific window", "emb": to_blob(specific)}]
    rules = [{"it_code": "WI A", "chunk_id": 1, "rule": "The supplier's description must be provided.", "emb": to_blob(generic)},
             {"it_code": "WI B", "chunk_id": 2, "rule": "Fill rate 95 % minimum.", "emb": to_blob(specific)},
             {"it_code": "WI B", "chunk_id": 2, "rule": "The sleeve must be wrapped so that every wire stays inside.",
              "emb": to_blob(specific)}]
    hub = lambda M: np.sort(R @ M.T, axis=0)[-3:].mean(axis=0)  # noqa: E731  (as engine._hubs, K = 3)
    hubs = (hub(np.vstack([generic, specific])), hub(np.vstack([generic, specific, specific])))
    saved, e.config.IT_HUB_WEIGHT = e.config.IT_HUB_WEIGHT, weight
    try:
        cands, rel, _, _ = e._candidates([{}] * 3, R, chunks, rules, {"WI A": {}, "WI B": {}}, hubs)
    finally:
        e.config.IT_HUB_WEIGHT = saved
    return [t for _, t in sorted(zip(rel[0], (c[3] for c in cands[0])), reverse=True)]


def _picked(per_family: bool, statement="The supplier shall submit the PPAP."):
    """ITs shown to the judge for candidate passages of a PPAP requirement (engine._pick_its)."""
    direction = {"WI 3476-11 A4": "internal_units"}
    knowledge = {c: {"profile": {"direction": direction.get(c, "customer_or_production")}} for c in
                 ("WI 3326-11", "WI 3326-11 A3", "WI 3326-11 A1", "WI 3069-11", "WI 3476-11", "WI 3476-11 A4")}
    cands = [("WI 3326-11 A3", 1, 0.70, ""), ("WI 3326-11 A1", 2, 0.69, ""), ("WI 3326-11", 3, 0.68, ""),
             ("WI 3476-11 A4", 4, 0.65, ""), ("WI 3069-11", 5, 0.60, ""), ("WI 3476-11", 6, 0.55, ""),
             ("WI 3326-11 A3", 7, 0.50, "")]
    saved, e.config.IT_PER_FAMILY = e.config.IT_PER_FAMILY, per_family
    try:
        return [c for c, _, _ in e._pick_its({"statement": statement, "quote": ""}, cands, [c[2] for c in cands],
                                             knowledge)]
    finally:
        e.config.IT_PER_FAMILY = saved

_IT_TEXT = "Os PPAPs John Deere devem ser carregados no portal cliente antes do envio das cablagens."


def _verified(verifier: dict | None, violates=False, value_conflict=False, judge_evidence="judge evidence"):
    """engine._verify on a judge conflict with stubbed LLM answers: verifier = the verification answer (None = the
    call fails), violates = the narrow conflict check's answer. Returns (fields to overwrite, conflict checks made)."""
    calls = []

    def chat_json(system, user, schema, **kw):
        if system == e.prompts.CONFLICT_CHECK_SYSTEM:
            calls.append(user)
            return {"requirement_demands": "", "rule_demands": "", "same_thing": True, "only_missing": False,
                    "violates": violates}
        if verifier is None:
            raise e.llm.LLMError("output truncated at 2400 tokens")
        return {"reasoning": "r", "same_activity": True, "already_covered": False, "context_removes": False,
                "it_stricter": False, "missing": "approval", "action": "Add the approval.", **verifier}

    it = {"code": "WI X", "title": "PPAP", "excerpts": [{"text": _IT_TEXT}], "rules": []}
    r = {"id": 1, "client": "John Deere", "doc": "D", "page": 1, "section": "", "quote": "q",
         "statement": "The supplier shall not ship parts before PPAP approval."}
    saved, e.llm.chat_json = e.llm.chat_json, chat_json
    try:
        out = e._verify(r, it, {"verdict": "conflict", "explanation": "x", "evidence": judge_evidence,
                                "value_conflict": value_conflict})
    finally:
        e.llm.chat_json = saved
    return {k: out.get(k) for k in ("verdict", "evidence", "verified") if k in out}, len(calls)


def _preset(**env):
    """config values with the given COMPLYAI_* variables set (config is re-read, then restored)."""
    import importlib
    import os
    keys = ("COMPLYAI_PRESET", "COMPLYAI_CHAT_MODEL", "COMPLYAI_THINK_MODEL", "COMPLYAI_NUM_CTX", "COMPLYAI_LLM_WORKERS",
            "COMPLYAI_VERIFY_MAX_TOKENS")
    saved = {k: os.environ.pop(k, None) for k in keys}
    os.environ.update({f"COMPLYAI_{k.upper()}": str(v) for k, v in env.items()})
    try:
        c = importlib.reload(e.config)
        return c.CHAT_MODEL, c.THINK_MODEL, c.NUM_CTX, c.LLM_WORKERS, c.VERIFY_MAX_TOKENS
    except ValueError as err:
        return str(err)[:30]
    finally:
        for k in keys:
            os.environ.pop(k, None)
            if saved[k] is not None:
                os.environ[k] = saved[k]
        importlib.reload(e.config)


def _concurrency(chat_slots: int, chat_while_busy=False):
    """Most document LLM calls running at once with LLM_WORKERS = 4 and the given CHAT_SLOTS (stubbed LLM); with
    chat_while_busy, whether an interactive call started while document calls held every document slot."""
    import threading
    import time
    lock, state = threading.Lock(), {"now": 0, "max": 0}
    saved = e.llm._chat_json, e.config.CHAT_SLOTS, e.config.LLM_WORKERS

    def fake(system, user, *a):
        if user == "chat":
            return {"started_while_busy": state["now"] == state["max"] > 0}
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
        time.sleep(0.05)
        with lock:
            state["now"] -= 1
        return {}
    e.llm._chat_json, e.config.CHAT_SLOTS, e.config.LLM_WORKERS = fake, chat_slots, 4
    try:
        docs = threading.Thread(target=e._pmap, args=(lambda _: e.llm.chat_json("", "doc", {}), range(8)))
        docs.start()
        time.sleep(0.02)
        chat = e.llm.chat_json("", "chat", {}, interactive=True)["started_while_busy"] if chat_while_busy else None
        docs.join()
    finally:
        e.llm._chat_json, e.config.CHAT_SLOTS, e.config.LLM_WORKERS = saved
    return (state["max"], chat) if chat_while_busy else state["max"]


CASES = [
    # one LLM request kept free for the app's chat while documents are processed (server.py sets CHAT_SLOTS=1)
    ("CLI: documents use all 4 parallel requests", _concurrency(0), 4),
    ("server: documents use 3 of 4, chat starts at once", _concurrency(1, chat_while_busy=True), (3, True)),
    ("chat slots never leave documents without a request", (_concurrency(9)), 1),
    ("chat history sent as real turns, question last", [m["role"] for m in e.llm._payload(
        "s", "q", {}, 10, False, [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"},
                                  {"role": "user", "content": ""}])[1]["messages"]],
     ["system", "user", "assistant", "user"]),
    # project chat (complyai/chat.py): ids / IT codes named in the conversation, follow-ups, history
    ("chat: ids and IT codes named", ch.named_ids(["o requisito 509 e o alerta nº 1379",
                                                   "WI 3326-11 A3, IT 3535-11 Anexo 5, VA 3160 A2, wi3069-11"]),
     ([509], [1379], ["WI 3326-11 A3", "IT 3535-11 A5", "VA 3160 A2", "WI 3069-11"])),
    ("chat: 'o segundo desses' -> 2", ch.ordinal("E o segundo desses, que IT o cobre?"), 2),
    ("chat: 'o último' -> last", ch.ordinal("e o último?"), -1),
    ("chat: 'segundo o cliente' is no ordinal", ch.ordinal("segundo o cliente, que IT se aplica?"), None),
    ("chat: follow-ups that point back at the previous answer",
     [ch.points_back(q) for q in ("Explain that IT", "e essa IT?", "What does it cover?", "Explica-me isso",
                                  "Which IT covers crimping?", "Que ITs temos sobre calibração?")],
     [True, True, True, True, False, False]),
    ("chat: app's duplicated question dropped, history starts with a question",
     [t["role"] for t in ch.history_turns([{"role": "assistant", "content": "olá"}, {"role": "user", "content": "a"},
                                           {"role": "assistant", "content": "b"}, {"role": "user", "content": "q"}],
                                          "q")], ["user", "assistant"]),
    ("chat: Markdown removed for the app", ch.plain_text("## Ficheiros\n* **WI 3404-11 A5**: `LocalLLM/x.pdf`"),
     "Ficheiros\n- WI 3404-11 A5: LocalLLM/x.pdf"),
    ("chat: long earlier answers shortened", len(ch.history_turns(
        [{"role": "user", "content": "a"}, {"role": "assistant", "content": "x" * 5000}], "q")[1]["content"]),
     ch.TURN_CHARS + 4),
    # server presets: the default is the measured setup, single variables override a preset (2026-11-12)
    ("preset default = measured setup", _preset(), ("qwen3:8b", "qwen3:8b", 4096, 4, 2400)),
    ("preset gpu12 = default", _preset(preset="gpu12"), _preset()),
    ("preset gpu8: same model, 2 parallel", _preset(preset="gpu8"), ("qwen3:8b", "qwen3:8b", 4096, 2, 2400)),
    ("preset gpu6: smaller model", _preset(preset="GPU6"), ("qwen3:4b", "qwen3:4b", 4096, 2, 2400)),
    ("preset gpu48: longer context, larger verify budget", _preset(preset="gpu48"),
     ("qwen3:32b", "qwen3:32b", 8192, 8, 4096)),
    ("preset + single overrides", _preset(preset="gpu24", chat_model="Qwen/Qwen3-30B-A3B", think_model="gpt-oss:20b",
                                          llm_workers=6), ("Qwen/Qwen3-30B-A3B", "gpt-oss:20b", 4096, 6, 2400)),
    ("unknown preset refused", _preset(preset="gpu10"), "COMPLYAI_PRESET='gpu10' is not"),
    # conflicts: a narrow check must confirm them, the contradicting rule must be real IT text (2026-11-12)
    ("conflict confirmed by the narrow check", _verified({"verdict": "conflict", "contradicting_rule": _IT_TEXT}, True),
     ({"verdict": "conflict", "evidence": _IT_TEXT, "verified": 1}, 1)),
    ("conflict not confirmed -> gap, judge evidence kept",
     _verified({"verdict": "conflict", "contradicting_rule": _IT_TEXT}, False), ({"verdict": "partial", "verified": 1}, 1)),
    ("contradicting rule not in the IT, judge evidence neither -> gap, no check",
     _verified({"verdict": "conflict", "contradicting_rule": "Shipping is allowed before any customer approval."}, True),
     ({"verdict": "partial", "verified": 1}, 0)),
    ("translated contradicting rule -> the judge's real IT evidence is checked",
     _verified({"verdict": "conflict", "contradicting_rule": "John Deere PPAPs must be uploaded before shipping."}, True,
               judge_evidence=_IT_TEXT), ({"verdict": "conflict", "evidence": _IT_TEXT, "verified": 1}, 1)),
    ("verification failed on a conflict -> gap", _verified(None), ({"verdict": "partial", "verified": 0}, 0)),
    ("verification failed on a numeric conflict -> kept", _verified(None, value_conflict=True), ({"verified": 0}, 0)),
    ("numeric conflict: no narrow check", _verified({"verdict": "conflict", "contradicting_rule": _IT_TEXT},
                                                    value_conflict=True),
     ({"verdict": "conflict", "evidence": _IT_TEXT, "verified": 1}, 0)),
    # document code: file-name identifier wins over a wrong number from the title block
    ("doc code 18227", e._doc_code("212020-011", "18227_013.pdf", "Standard Number 18227 ... 212020-011"), "18227"),
    ("doc code kept", e._doc_code("1E2358", "1E2358_32.pdf", "1E2358"), "1E2358"),
    ("doc code ignores month-year", e._doc_code("JDS-G223", "JDS-G223 Supplier Quality Manual_Nov2021.pdf", "x"),
     "JDS-G223"),
    ("doc code no candidates", e._doc_code(None, "Supplier Handbook-Portuguese-January 2026_0.pdf", "2026"),
     "Supplier Handbook-Portuguese-January 2026_0"),
    # revision suffix stripped so versions of one document match
    ("base code rev", e._base_code("DLW20803_revB"), "DLW20803"),
    ("base code version", e._base_code("SupplierQualityManual2022 version3.0"), "SupplierQualityManual2022"),
    # number grounding: statement numbers must exist in the source
    ("grounding catches 4,8 vs 48", e._numbers_ok("dentro de 4,8 horas", "em até 48 horas"), False),
    ("grounding decimal comma", e._numbers_ok("Ppk 1,67", "maior ou igual a 1,67"), True),
    ("grounding 1.50 == 1,5", e._numbers_ok("1.50", "1,5"), True),
    # same-unit value comparison
    ("values differ mm ranges", e._values_differ("extending 20 to 25 mm", "estendendo 10 a 15mm"), True),
    ("values equal mm ranges", e._values_differ("extending 10 to 15 mm", "estendendo a bandagem 10 a 15mm"), False),
    ("values differ % (no word boundary after %)", e._values_differ("at least 98 %", "de 95%- 100%."), True),
    ("values hours vs horas", e._values_differ("within 24 hours", "no prazo de 24 horas"), False),
    ("values different units ignored", e._values_differ("8D within 10 days", "6 semanas"), False),
    # ISO clause matching (section heading clause vs IT index clauses)
    ("clause 7.2 ~ 7.2.2", e._clause_match("7.2", "7.2.2"), True),
    ("clause in list", e._clause_match("8.2.3", "5.1.2, 8.2.2, 8.2.3"), True),
    ("clause deeper section", e._clause_match("8.5.1.2", "8.5.1"), True),
    ("clause no match", e._clause_match("8.2", "8.5.1"), False),
    # "magnet" IT texts: a text close to every requirement ranks below a specific one; short generic rules are out
    ("magnet: hub correction ranks the specific window first", _magnet(0.3)[0], "specific window"),
    ("magnet: without it the generic window wins", _magnet(0.0)[0], "generic window"),
    ("magnet: short generic rule not a candidate", "The supplier's description must be provided." in _magnet(0.3), False),
    ("magnet: short rule with a number kept", "Fill rate 95 % minimum." in _magnet(0.3), True),
    # IT selection: a base IT and its annexes take one slot; internal-unit ITs skipped before the slots are filled
    ("IT family: one slot per IT + annexes", _picked(True), ["WI 3326-11 A3", "WI 3069-11", "WI 3476-11"]),
    ("IT family off: every annex its own IT", _picked(False), ["WI 3326-11 A3", "WI 3326-11 A1", "WI 3326-11"]),
    ("IT family: internal IT allowed for sub-suppliers",
     _picked(True, "The supplier shall make its sub-suppliers submit the PPAP."),
     ["WI 3326-11 A3", "WI 3476-11 A4", "WI 3069-11"]),
    ("matrix main sheet excludes index candidates, keeps assessed relations",
     dict(ex._section_counts([{"id": 1}], {1: [
         {"it_code": "WI 3326-11", "source": "text", "verdict": "partial"},
         {"it_code": "WI 3230-11", "source": "catalog", "verdict": "candidate"},
         {"it_code": "WI 3077-11", "source": "text", "verdict": "not_related"},
     ]}, assessed_only=True)), {"WI 3326-11": 1}),
    ("matrix exclusion hides only the specified section and IT",
     (ex._visible_matrix_codes("2.3", ["WI 3326-11", "WI 3444-11"], {("2.3", "WI 3326-11")}),
      ex._visible_matrix_codes("2.0", ["WI 3326-11"], {("2.3", "WI 3326-11")})),
     (["WI 3444-11"], ["WI 3326-11"])),
    ("matrix export removes the title header but keeps columns and data", _compact_matrix(),
     ("columns", "data", 0)),
    # direction filter: requirements mentioning sub-suppliers may use own-supplier ITs
    ("sub-supplier mentioned", bool(e.SUBSUPPLIER_RE.search("análise de subfornecedor em 15 dias")), True),
    ("sub-supplier: seus fornecedores", bool(e.SUBSUPPLIER_RE.search("garantir que seus fornecedores cumpram")), True),
    ("no sub-supplier", bool(e.SUBSUPPLIER_RE.search("analisar peças devolvidas pela Cummins")), False),
    # parser heading heuristics
    ("IT code from file name", e._it_code_from({"source_file": "WI-3234-11-A1.pdf", "first_pages_text": ""}),
     "WI 3234-11 A1"),
    ("IT code ignores template 'P4000 Anexo 3'",
     e._it_code_from({"source_file": "WI-3164-11.pdf", "first_pages_text": "WI 3164-11\nP4000 Anexo 3, Revisão"}),
     "WI 3164-11"),
    ("central procedure code (VA, no plant suffix)",
     e._it_code_from({"source_file": "VA-3160-A2_associado a WI-3550-11.pdf", "first_pages_text": ""}), "VA 3160 A2"),
    ("annex code with 'IT 3 069-11 Anexo 3' on the page",
     e._it_code_from({"source_file": "scan.pdf", "first_pages_text": "IT 3 069-11  Anexo 3  (Ed. 09.18)"}),
     "WI 3069-11 A3"),
    # context lock: quotes must come from the passage
    ("quote found in passage", e._overlap("keep records for 10 years", "The supplier shall keep records for 10 years."),
     1.0),
    ("invented quote not found", e._overlap("notify within 24 hours", "The supplier shall keep records for 10 years."),
     0.0),
    ("short quote compared as text", e._overlap("8D", "open an 8D report"), 1.0),
    # parser: heading numbers and their depth
    ("heading number 5.4.3", p._HEAD_NUM.match("5.4.3 Terminal Crimp Criteria")["num"], "5.4.3"),
    ("heading letter AA.", p._HEAD_NUM.match("AA. Auditoria Interna (9.2)")["num"], "AA."),
    ("lower-case list item is no heading", p._HEAD_NUM.match("a. ANSI J-Std-004"), None),
    ("depth 1.0 -> 1", p._number_depth("1.0"), 1),
    ("depth 5.10 -> 2", p._number_depth("5.10"), 2),
    ("depth 6.1.3. -> 3", p._number_depth("6.1.3."), 3),
    ("numbered requirement is no heading", bool(p._MODAL.search("Devices used for heating shall be controlled")),
     True),
    ("continued heading", bool(p._CONTINUED.search("PACKAGING (CONTINUED)")), True),
    ("revision log is history", bool(p._HISTORY.search("LOG DE REVISÃO FF")), True),
    ("page number footer", bool(p._PAGE_NO.match("Página 3 de 44")), True),
    ("running footer key ignores digits", p._key("Page 3 of 9") == p._key("Page 4 of 9"), True),
    # parser: tables of contents (number label printed left of the text = same level as the text)
    ("TOC levels by indentation", _toc((83, "A. Promessa da marca ........ 4"), (144, "1. Verificação ........ 9"),
                                       (162, "Conformidade de Produtos ........ 13"), (83, "B. Escopo ........ 5")),
     [("promessa da marca", 1), ("verificação", 2), ("conformidade de produtos", 2), ("escopo", 1)]),
    ("TOC multi-column nav bar is flat", _toc((86, "Introduction ....... 2"), (224, "Process Adherence ....... 8"),
                                              (361, "Tooling ....... 14"), (498, "Warranty ....... 21")),
     [("introduction", 1), ("process adherence", 1), ("tooling", 1), ("warranty", 1)]),
    # parser: table rows become self-contained lines; stacked cell values are split into rows
    ("table rows", p._table_lines(p.Table(1, (0, 0, 1, 1), [["Abbreviation", "Definition"], ["BOM", "Bill of Materials"]])),
     ["Abbreviation: BOM; Definition: Bill of Materials"]),
    ("hyphen kept when joining lines", p._join_lines([p.Line(1, 0, 0, 1, 1, "adequando-", 10, False),
                                                      p.Line(1, 0, 12, 1, 13, "se ao tipo", 10, False)]),
     "adequando-se ao tipo"),
    # reranker input: values masked on both sides (topic, not agreement), identifiers kept
    ("rerank masks values", r.mask_values("fill rate of 95%- 100%, 10 a 15mm, within 24 hours, Ppk 1,67"),
     "fill rate of N%- N%, N a Nmm, within N hours, Ppk N"),
    ("rerank keeps identifiers", r.mask_values("ISO 9001, IATF 16949, WI 3600-11, 8D report, step D3, Anexo A5"),
     "ISO 9001, IATF 16949, WI 3600-N, 8D report, step D3, Anexo A5"),
    # reranker input: a passage is scored sentence by sentence; short fragments join the next one
    ("rerank sentences", r.sentences("4.1.2 – Torcer a manga sobre os fios até ficar justo. Deve ser alcançada uma "
                                     "taxa de preenchimento da manga de 95%- 100%. Nota: ver tábua."),
     ["4.1.2 – Torcer a manga sobre os fios até ficar justo.",
      "Deve ser alcançada uma taxa de preenchimento da manga de 95%- 100%. Nota: ver tábua."]),
    ("rerank table cells", r.sentences("Containment Actions | Responsible | DueDate | Indicar as ações de contenção "
                                       "imediatas para cada ação"),
     ["Containment Actions Responsible DueDate Indicar as ações de contenção imediatas para cada ação"]),
    # customers named in IT text (review feedback 2026-11: IT text for another customer is no evidence)
    ("customer column 'CAT -PERKINS'", cu.named("CAT -PERKINS"), {"Caterpillar"}),
    ("customer misspelt 'John-Deer'", cu.named("Para os clientes Fendt, John-Deer e Agco"), {"AGCO", "John Deere"}),
    ("customers given as examples do not count", cu.named("aprovação pelo cliente no seu portal (ex. CAT e VOLVO CE)"),
     set()),
    ("lower-case 'cat' is no customer", cu.named("the cat label"), set()),
    ("client name canonical", cu.canonical("Deere & Company"), "John Deere"),
    ("scope: other customer's column excluded", cu.applies(e._scope(_window("JOHN DEERE"), {}), "Cummins"), False),
    ("scope: own column kept", cu.applies(e._scope(_window("CUMMINS"), {}), "Cummins"), True),
    ("scope: section heading names the customer",
     e._scope(_window(path=["Etiquetas", "ETIQUETA CLIENTE CATERPILLAR [Código de barras]"]), {}), {"Caterpillar"}),
    ("scope: IT written for one customer", e._scope(_window(it_code="WI 3600-11"), {"WI 3600-11": {"scope": {"John Deere"}}}),
     {"John Deere"}),
    ("scope: general text for every customer", e._scope(_window(path=["4 Realização"]), {}), set()),
    ("rule naming a customer keeps it", e._rule_scope("AGCO: por norma as saídas olhal não levam etiqueta", set()),
     {"AGCO"}),
    ("masking: other customers' sentences removed",
     e._mask_other_customers("Each packaging must be labelled. AGCO: no label on eyelets. Cummins: tag every harness.",
                             "Cummins"), "Each packaging must be labelled. Cummins: tag every harness."),
    # permissions / exemptions: an IT that does more can never violate them (conflict -> "IT stricter")
    ("permission: exemption unless requested",
     _perm("The supplier is not required to report reference and basic dimensions unless specifically requested."), True),
    ("permission: supplier may use", _perm("The supplier may use internal supplier markings, such as barcodes."), True),
    ("permission with approval is left to the verifier",
     _perm("The supplier may use a Special Level 4 PPAP upon agreement with Cummins SQE."), False),
    ("obligation is no permission", _perm("The supplier shall report all toleranced dimensions."), False),
    ("'may be required' is no permission", _perm("The supplier may be required to submit additional samples."), False),
    ("'may not' is a prohibition", _perm("The supplier may not change the process without approval."), False),
    # action plans start with an imperative verb
    ("action: passive -> verb first", e.action_text("The IT must be updated to include the DL numbers."),
     "Update the IT to include the DL numbers."),
    ("action: 'LEONI must add'", e.action_text("LEONI must explicitly add a rule to this IT."), "Add a rule to this IT."),
    ("action: 'needs to state'", e.action_text("The IT needs to explicitly state that black is preferred."),
     "Update the IT to explicitly state that black is preferred."),
    ("action: lower-case verb", e.action_text("update IT to state 'two wraps'"), "Update IT to state 'two wraps'"),
    ("action: verb kept", e.action_text("Clarify the retention period."), "Clarify the retention period."),
    ("action: description kept after 'Review the IT'", e.action_text("The IT requires annual checks only.")[:15],
     "Review the IT: "),
    ("action: none", e.action_text("No action needed."), ""),
    # parser: a customer column read line by line (words of tiny text in one merged cell)
    ("column words -> paragraphs", p._word_paragraphs([(0, 0, 10, 3.4, "20.2", 0, 0, 0), (11, 0, 30, 3.4, "Apply", 0, 0, 1),
                                                       (0, 4.6, 20, 8, "the", 0, 1, 0), (0, 9.2, 5, 12.6, "•", 0, 2, 0),
                                                       (6, 9.2, 30, 12.6, "John", 0, 2, 1)]),
     ["20.2 Apply the", "• John"]),
    ("customer column split keeps its heading", p._split_column("JOHN DEERE\n" + "a" * 50 + "\n" + "b" * 50, 70),
     ["JOHN DEERE\n" + "a" * 50, "JOHN DEERE\n" + "b" * 50]),
]

# English / Portuguese display mode (complyai/i18n.py)
from complyai import i18n  # noqa: E402
_BI = _bilingual()
CASES += [
    ("lang codes", [i18n.code(x) for x in ("pt", "PT-pt", "Português", "Portuguese", "en", None, "English")],
     ["pt", "pt", "pt", "pt", "en", "en", "en"]),
    ("detect English", i18n.detect("The supplier shall keep the records for each harness."), "en"),
    ("detect Portuguese", i18n.detect("Os registos devem ser mantidos pelo fornecedor durante 15 anos."), "pt"),
    ("detect German", i18n.detect("Der Lieferant muss die Prüfung für jeden Kabelbaum dokumentieren."), "de"),
    ("codes and numbers are never sent", [i18n.needs(t, "pt") for t in ("WI 3164-11", "≥ 1.67", "", "8D")],
     [False, False, False, False]),
    ("file names used as titles are not translated", i18n.needs("SupplierQualityManual2022 version3.0.pdf", "pt"),
     False),
    ("chat: fixed answer language in a language mode", ("Answer in English" in i18n.prompts.chat_system("en"),
                                                        "language of the user's question" in
                                                        i18n.prompts.chat_system("pt")), (True, False)),
    ("short labels without a clue are sent (the model returns them unchanged)", i18n.needs("Ppk", "pt"), True),
    ("text already in the language is not sent", i18n.needs("O fornecedor deve manter os registos.", "pt"), False),
    ("numbers compared as digit runs", i18n.numbers("1,5 mm em 10 dias") == i18n.numbers("1.5 mm in 10 days"), True),
    ("jobs: each text only into the other language", _BI["jobs"],
     sorted([("documents", "title", "en"), ("documents", "title", "pt"), ("it_catalog", "title", "en"),
             ("req_it_links", "action", "pt"), ("req_it_links", "evidence", "en"),
             ("req_it_links", "explanation", "pt"), ("requirements", "quote", "en"),
             ("requirements", "statement", "pt")])),
    ("translations stored, rerun has nothing left", (_BI["texts"], _BI["again"]), (8, 0)),
    ("translation calls use their own context rule", _BI["grounding"], {True}),
    ("PT view: statement translated", _BI["pt statement"], "PT:The supplier shall keep records for 15 years."),
    ("EN view: Portuguese quote translated", _BI["en quote"], "EN:Os registos devem ser mantidos durante 15 anos."),
    ("PT view: Portuguese quote kept as written", _BI["pt quote (already pt)"],
     "Os registos devem ser mantidos durante 15 anos."),
    ("marker kept out of the translation, shown in the language", _BI["en evidence"],
     "[not verbatim] EN:Os registos são mantidos 10 anos."),
    ("marker of an untranslated text shown in the language", _BI["pt evidence"],
     "[não literal] Os registos são mantidos 10 anos."),
    ("PT view: action translated from its verb-first form", _BI["pt action"], "PT:Update the IT to keep 15 years."),
    ("edited source -> stale translation not shown", _BI["stale"], "The supplier shall keep records for 20 years."),
    ("IT index title translated (key = code)", _BI["catalog en"], "EN:Formação"),
    ("dropped number redone alone, all numbers kept", _BI["ok flags"], [1] * 8),
    ("translation with changed numbers: original shown, retried next run", _BI["bad numbers"],
     ("Os registos devem ser mantidos durante 15 anos.", [("requirements", "quote")])),
    ("EN view: untranslated action gets the verb-first form", _BI["en action"], "Update the IT to keep 15 years."),
    ("fixed labels", (i18n.View(None, "pt").t("Conflict"), i18n.View(None, "en").t("Conflict")),
     ("Conflito", "Conflict")),
]

def _auth():
    """Password hashing, login, tokens and the admin / guest gate (complyai/auth.py), in-memory."""
    from complyai import auth
    from complyai.store import Store
    st = Store(":memory:")
    auth.create_user(st, "Admin", "secret-pw-1", role="admin")
    out = {}
    out["wrong pw"] = auth.verify_login(st, "admin", "nope")
    out["right pw (username case-insensitive)"] = auth.verify_login(st, "ADMIN", "secret-pw-1")
    h1, h2 = auth.hash_password("abc"), auth.hash_password("abc")
    out["hash hides the password"] = "abc" not in h1
    out["hash is salted (two differ)"] = h1 != h2
    out["verify ok / bad"] = (auth.verify_password("abc", h1), auth.verify_password("abcd", h1))
    out["argon2id scheme"] = h1.startswith("$argon2id$")
    hs = auth.hash_password("abc", scheme="scrypt")
    out["scrypt fallback self-describing + verifies"] = (
        hs.startswith("scrypt$"), auth.verify_password("abc", hs), auth.verify_password("x", hs))
    sess = auth.login(st, "admin", "secret-pw-1")
    out["login role"] = sess["role"]
    out["token stored only hashed"] = st.one("SELECT 1 FROM sessions WHERE token_hash=?", (sess["token"],)) is None
    out["check token -> user"] = auth.check_token(st, sess["token"])["username"]
    out["is_admin for admin token"] = auth.is_admin(st, sess["token"])
    out["garbage token rejected"] = auth.check_token(st, "garbage")
    auth.create_user(st, "bob", "pw-bob-123", role="guest")
    gt = auth.login(st, "bob", "pw-bob-123")["token"]
    out["guest token is not admin"] = auth.is_admin(st, gt)
    out["expired token rejected"] = auth.check_token(st, auth.issue_token(st, "admin", "admin", ttl_hours=-1))
    auth.revoke_token(st, sess["token"])
    out["revoked token rejected"] = auth.check_token(st, sess["token"])
    return out


def _editing():
    """Admin edits write to the DB, keep findings in sync, stamp + protect rows, audit, and reject bad input."""
    import tempfile
    from complyai import config as cfg, editing
    from complyai.store import Store
    old_notif, cfg.NOTIFICATIONS_PATH = cfg.NOTIFICATIONS_PATH, Path(tempfile.gettempdir()) / "complyai_test_notif.jsonl"
    try:
        st = Store(":memory:")
        doc = st.insert("documents", kind="CSR", code="CUST", client="Cummins", title="Handbook", status="active")
        req = st.insert("requirements", doc_id=doc, page=3, section="A", statement="Tape width 20 mm.",
                        quote="q", status="active")
        link = st.insert("req_it_links", req_id=req, it_code="WI 3236-11", it_doc_id=doc, source="text",
                         verdict="not_related", explanation="", action="", evidence="IT text")
        st.commit()
        out = {}
        editing.edit_requirement(st, "admin", req, {"statement": "Tape width 25 mm."})
        r = st.one("SELECT * FROM requirements WHERE id=?", (req,))
        out["requirement edited + stamped"] = (r["statement"], r["edited_by"]) == ("Tape width 25 mm.", "admin")
        out["edited requirement protected from reassess"] = e._protected_req_ids(st, [req]) == {req}
        try:
            editing.edit_requirement(st, "admin", req, {"doc_id": 99}); out["unknown field rejected"] = "no error"
        except editing.EditError:
            out["unknown field rejected"] = "rejected"
        editing.edit_link(st, "admin", link, verdict="conflict", action="fix the IT")
        f = st.one("SELECT * FROM findings WHERE req_id=? AND it_code=?", (req, "WI 3236-11"))
        out["conflict verdict creates a finding"] = (f["type"], f["severity"], f["status"]) == ("CONFLICT", "high", "open")
        out["admin verdict protects the link too"] = e._protected_req_ids(st, [req]) == {req}
        editing.edit_link(st, "admin", link, verdict="compliant")
        out["compliant verdict dismisses the finding"] = st.one(
            "SELECT status FROM findings WHERE req_id=? AND it_code=?", (req, "WI 3236-11"))["status"]
        try:
            editing.edit_link(st, "admin", link, verdict="banana"); out["bad verdict rejected"] = "no error"
        except editing.EditError:
            out["bad verdict rejected"] = "rejected"
        out["every change audited"] = st.one("SELECT COUNT(*) AS n FROM edits")["n"] > 0
        return out
    finally:
        cfg.NOTIFICATIONS_PATH = old_notif


_AU, _ED = _auth(), _editing()
CASES += [
    ("auth: wrong password -> no role", _AU["wrong pw"], None),
    ("auth: right password -> role (username case-insensitive)", _AU["right pw (username case-insensitive)"], "admin"),
    ("auth: stored hash does not contain the password", _AU["hash hides the password"], True),
    ("auth: hashing is salted (same password, different hash)", _AU["hash is salted (two differ)"], True),
    ("auth: verify accepts the right and rejects the wrong password", _AU["verify ok / bad"], (True, False)),
    ("auth: default scheme is Argon2id", _AU["argon2id scheme"], True),
    ("auth: scrypt fallback is self-describing and verifies", _AU["scrypt fallback self-describing + verifies"],
     (True, True, False)),
    ("auth: login returns the role", _AU["login role"], "admin"),
    ("auth: the clear token is never stored (only its hash)", _AU["token stored only hashed"], True),
    ("auth: a valid token resolves to its user", _AU["check token -> user"], "admin"),
    ("auth: an admin token passes the admin gate", _AU["is_admin for admin token"], True),
    ("auth: a garbage token is rejected", _AU["garbage token rejected"], None),
    ("auth: a guest token does not pass the admin gate", _AU["guest token is not admin"], False),
    ("auth: an expired token is rejected", _AU["expired token rejected"], None),
    ("auth: a revoked token is rejected", _AU["revoked token rejected"], None),
    ("edit: a requirement edit is stored and stamped with the editor", _ED["requirement edited + stamped"], True),
    ("edit: an edited requirement is protected from a later reassess", _ED["edited requirement protected from reassess"], True),
    ("edit: a field that is not editable is rejected", _ED["unknown field rejected"], "rejected"),
    ("edit: setting verdict=conflict creates the matching alert", _ED["conflict verdict creates a finding"], True),
    ("edit: an admin verdict protects the requirement from reassess", _ED["admin verdict protects the link too"], True),
    ("edit: setting verdict=compliant dismisses the alert", _ED["compliant verdict dismisses the finding"], "dismissed"),
    ("edit: an invalid verdict is rejected", _ED["bad verdict rejected"], "rejected"),
    ("edit: every change is written to the audit trail", _ED["every change audited"], True),
]

failed = 0
for name, got, want in CASES:
    ok = got == want
    failed += not ok
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  (got {got!r}, expected {want!r})"))
print(f"{len(CASES) - failed}/{len(CASES)} passed")
sys.exit(1 if failed else 0)
