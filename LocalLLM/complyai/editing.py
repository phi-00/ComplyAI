"""Admin edits to stored data (gated by complyai/auth.py; called from server.py write endpoints).

Scope (user decision 2026-12-04): matrix results -- an IT link's verdict / action / explanation, the
section <-> IT mappings and exclusions -- and the extracted requirement data (statement, quote, category,
obligation, parameters). Every change is written to the live database (so it is "synced to the server"),
appended to the `edits` audit trail with the editor's name, and stamps the row `edited_by` / `edited_at`;
a stamped requirement is then left untouched by a later reassess (engine._protected_req_ids).

Two honest limits, by design:
 * Editing a requirement's text does NOT re-embed it, so the semantic IT retrieval still uses the original
   wording until the requirement is deliberately re-assessed. The edit changes what is shown and exported.
 * Changing a verdict re-syncs the matching CONFLICT / GAP / IT_STRICTER finding (the alert the app shows),
   but does not re-run the LLM: the admin's verdict is taken as the truth.
"""
from . import auth, store
from .engine import ALERT_TYPE, action_text

# Fields an admin may edit, per table. Anything else is rejected.
REQ_FIELDS = ("statement", "quote", "category", "obligation", "parameters_json", "quality_note")
FINDING_FIELDS = ("status", "action", "severity", "title", "detail")
VERDICTS = ("compliant", "partial", "conflict", "stricter", "not_related")
FINDING_STATUS = ("open", "dismissed", "resolved")


class EditError(ValueError):
    """A rejected edit (unknown field, bad value, missing row)."""


# --- requirements ----------------------------------------------------------------------------------------
def edit_requirement(st: store.Store, username: str, req_id: int, fields: dict) -> dict:
    """Edit allowed fields of a requirement as `username`: audit each change, stamp the row so a re-analysis keeps it, return the changed fields."""
    row = st.one("SELECT * FROM requirements WHERE id=?", (req_id,))
    if not row:
        raise EditError(f"no requirement {req_id}")
    bad = set(fields) - set(REQ_FIELDS)
    if bad:
        raise EditError(f"requirement fields not editable: {', '.join(sorted(bad))}")
    changed = {}
    for field, value in fields.items():
        if (row[field] or "") == (value or ""):
            continue
        auth.record_edit(st, username, "requirements", req_id, field, row[field], value)
        changed[field] = value
    if changed:
        st.update("requirements", req_id, edited_by=username, edited_at=store.now(), **changed)
        st.commit()
    return dict(st.one("SELECT * FROM requirements WHERE id=?", (req_id,)))


# --- IT links (matrix verdict / action) ------------------------------------------------------------------
def edit_link(st: store.Store, username: str, link_id: int, verdict: str | None = None,
              action: str | None = None, explanation: str | None = None) -> dict:
    """Change the verdict / action / explanation of a requirement-IT link and re-sync its CONFLICT / GAP / IT_STRICTER alert without the LLM."""
    row = st.one("SELECT * FROM req_it_links WHERE id=?", (link_id,))
    if not row:
        raise EditError(f"no IT link {link_id}")
    if verdict is not None and verdict not in VERDICTS:
        raise EditError(f"verdict must be one of {VERDICTS}")
    changed = {}
    if verdict is not None and verdict != row["verdict"]:
        auth.record_edit(st, username, "req_it_links", link_id, "verdict", row["verdict"], verdict)
        changed["verdict"] = verdict
    if action is not None:
        action = action_text(action)
        if action != (row["action"] or ""):
            auth.record_edit(st, username, "req_it_links", link_id, "action", row["action"], action)
            changed["action"] = action
    if explanation is not None and explanation != (row["explanation"] or ""):
        auth.record_edit(st, username, "req_it_links", link_id, "explanation", row["explanation"], explanation)
        changed["explanation"] = explanation
    if changed:
        st.update("req_it_links", link_id, edited_by=username, edited_at=store.now(), **changed)
        st.commit()
        _sync_finding(st, username, dict(st.one("SELECT * FROM req_it_links WHERE id=?", (link_id,))))
    return dict(st.one("SELECT * FROM req_it_links WHERE id=?", (link_id,)))


def _sync_finding(st: store.Store, username: str, link: dict) -> None:
    """Keep the alert (finding) shown in the app consistent with an admin-set verdict, without an LLM run."""
    req = st.one("SELECT r.*, d.code AS doc FROM requirements r JOIN documents d ON d.id=r.doc_id WHERE r.id=?",
                 (link["req_id"],))
    if not req:
        return
    existing = st.one("SELECT * FROM findings WHERE req_id=? AND it_code=? AND type IN ('CONFLICT','GAP','IT_STRICTER')",
                      (link["req_id"], link["it_code"]))
    verdict = link["verdict"]
    if verdict in ALERT_TYPE:
        type_, severity = ALERT_TYPE[verdict]
        title = {"conflict": f"Conflict: {req['doc']} p.{req['page']} vs {link['it_code']}",
                 "partial": f"IT {link['it_code']} does not fully cover a requirement of {req['doc']} p.{req['page']}",
                 "stricter": f"IT {link['it_code']} is stricter than {req['doc']} p.{req['page']} requires "
                             f"(no compliance risk)"}[verdict]
        detail = (f"Requirement: {req['statement']}\nIT: {link['evidence'] or ''}\n"
                  f"Analysis: {link['explanation'] or ''}")
        if existing:
            st.update("findings", existing["id"], type=type_, severity=severity, title=title, detail=detail,
                      action=link["action"] or "", status="open")
            auth.record_edit(st, username, "findings", existing["id"], "verdict-sync", existing["type"], type_)
        else:
            fid = st.add_finding(type=type_, severity=severity, client=req["client"], req_id=req["id"],
                                 it_code=link["it_code"], doc_id=req["doc_id"], title=title, detail=detail,
                                 action=link["action"] or "")
            auth.record_edit(st, username, "findings", fid, "verdict-sync", "", type_)
    elif existing and existing["status"] == "open":
        st.update("findings", existing["id"], status="dismissed")
        auth.record_edit(st, username, "findings", existing["id"], "status", "open", "dismissed")
        st.commit()


# --- findings (alerts) directly --------------------------------------------------------------------------
def edit_finding(st: store.Store, username: str, finding_id: int, fields: dict) -> dict:
    """Edit allowed fields of an alert (status, action, severity, title, detail), with audit trail; returns the changed fields."""
    row = st.one("SELECT * FROM findings WHERE id=?", (finding_id,))
    if not row:
        raise EditError(f"no finding {finding_id}")
    bad = set(fields) - set(FINDING_FIELDS)
    if bad:
        raise EditError(f"finding fields not editable: {', '.join(sorted(bad))}")
    if "status" in fields and fields["status"] not in FINDING_STATUS:
        raise EditError(f"status must be one of {FINDING_STATUS}")
    changed = {}
    for field, value in fields.items():
        if (row[field] or "") == (value or ""):
            continue
        auth.record_edit(st, username, "findings", finding_id, field, row[field], value)
        changed[field] = value
    if changed:
        st.update("findings", finding_id, **changed)
        st.commit()
    return dict(st.one("SELECT * FROM findings WHERE id=?", (finding_id,)))


# --- section <-> IT mapping (matrix level) ---------------------------------------------------------------
def add_section_it(st: store.Store, username: str, doc_id: int, section: str, it_code: str,
                   reason: str = "added by admin") -> int:
    row_id = st.insert("section_its", doc_id=doc_id, section=section, it_code=it_code, reason=reason)
    auth.record_edit(st, username, "section_its", row_id, "add", "", f"{section} -> {it_code}")
    st.commit()
    return row_id


def remove_section_it(st: store.Store, username: str, row_id: int) -> None:
    row = st.one("SELECT * FROM section_its WHERE id=?", (row_id,))
    if not row:
        raise EditError(f"no section mapping {row_id}")
    st.db.execute("DELETE FROM section_its WHERE id=?", (row_id,))
    auth.record_edit(st, username, "section_its", row_id, "remove", f"{row['section']} -> {row['it_code']}", "")
    st.commit()


def add_exclusion(st: store.Store, username: str, doc_id: int, section: str, it_code: str,
                  reason: str = "excluded by admin") -> None:
    st.db.execute("INSERT OR REPLACE INTO matrix_exclusions (doc_id, section, it_code, reason) VALUES (?,?,?,?)",
                  (doc_id, section, it_code, reason))
    auth.record_edit(st, username, "matrix_exclusions", doc_id, "add", "", f"{section} -> {it_code}")
    st.commit()


def remove_exclusion(st: store.Store, username: str, doc_id: int, section: str, it_code: str) -> None:
    st.db.execute("DELETE FROM matrix_exclusions WHERE doc_id=? AND section=? AND it_code=?",
                  (doc_id, section, it_code))
    auth.record_edit(st, username, "matrix_exclusions", doc_id, "remove", f"{section} -> {it_code}", "")
    st.commit()


# --- read the audit trail --------------------------------------------------------------------------------
def recent_edits(st: store.Store, limit: int = 100):
    return st.q("SELECT * FROM edits ORDER BY id DESC LIMIT ?", (limit,))
