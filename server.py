import io
import json
import os
import sys
import threading
import tempfile
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from flask import Flask, request, jsonify, send_file
from werkzeug.utils import secure_filename

from openpyxl import load_workbook

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE / "LocalLLM"))   # para encontrar o pacote complyai
sys.path.insert(0, str(BASE / "PDF Extractor"))
# Um dos pedidos paralelos do servidor LLM fica reservado para o chat: o processamento de documentos usa no máximo
# os restantes (complyai config.CHAT_SLOTS), por isso uma pergunta no chat começa logo em vez de esperar pelo documento.
os.environ.setdefault("COMPLYAI_CHAT_SLOTS", "1")

from complyai.export import export_matrix
from complyai.store import Store
from complyai import auth, chat, config, editing, engine, i18n, llm

from complyai.parser import parse_pdf

# Abaixo disto (caracteres de texto em todo o documento) o PDF é tratado como digitalizado, sem camada de texto.
MIN_TEXTO_PDF = 200


def tem_camada_texto(pdf_path, minimo_por_pagina=30):
    """Um PDF digital curto (um formulário de uma página) também tem pouco texto depois de o leitor tirar cabeçalho e
    rodapé, mas tem camada de texto: não vai ao OCR. Só um PDF digitalizado (quase sem texto em todas as páginas)
    vai. 2026-11-29: o anexo WI 3069-11 A3 (324 caracteres) ia ao Docling e o texto lido já não era o guardado."""
    import fitz
    with fitz.open(pdf_path) as pdf:
        caracteres = sum(len(pagina.get_text().strip()) for pagina in pdf)
        return caracteres >= minimo_por_pagina * max(1, len(pdf))


def ler_pdf(pdf_path, folder):
    """PDF -> ParsedDocument. Usa o leitor do motor (complyai/parser.py), o mesmo com que foram feitas todas as
    análises e medições: o mesmo PDF dá sempre o mesmo texto, por isso um documento já carregado não é visto como
    uma nova versão, e as tabelas por cliente, o índice do PDF e a remoção de cabeçalhos/rodapés são aproveitados.
    Só um PDF digitalizado (sem camada de texto, que o leitor não consegue ler) passa pelo extrator Docling, que
    faz OCR; o Docling só é importado nesse caso."""
    parsed = parse_pdf(pdf_path)
    if sum(len(c.get("text") or "") for c in parsed.get("chunks", [])) >= MIN_TEXTO_PDF or tem_camada_texto(pdf_path):
        return parsed
    from extrator.docling_converter import convert_pdf_to_docling_json, save_paragraphs
    from complyai.docling_adapter import parse_paragraphs
    stem = Path(pdf_path).stem
    docling_json = convert_pdf_to_docling_json(str(pdf_path), Path(folder) / "extracted" / f"{stem}.json")
    docling_json_par = save_paragraphs(docling_json, Path(folder) / "paragraphs" / f"{stem}.json")
    return parse_paragraphs(docling_json_par, Path(pdf_path).name)


def request_lang():
    """Modo de língua da aplicação: ?lang=pt / ?lang=en (ou "lang" no corpo JSON); None = língua da análise.
    Os textos guardados vêm na língua pedida (traduções em complyai/i18n.py, feitas ao processar cada documento)."""
    lang = request.args.get("lang") or (request.get_json(silent=True) or {}).get("lang")
    return i18n.code(lang) if lang else None

PORT = 9000

FILES_DIR = "files"

# Folha Excel recebida pela aplicação.
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

app = Flask(__name__)
#logging.getLogger("werkzeug").setLevel(logging.ERROR)
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024

processing_jobs = {}
processing_jobs_lock = threading.Lock()


# ------------------------------------------------------------------------------------------------------------------
# Autenticação. Ver / ler os dados é livre (um "guest", sem conta). Editar exige um administrador: a aplicação pede o
# login no botão "Acesso de administrador", o servidor devolve um token temporário (complyai/auth.py) e cada endpoint
# de escrita verifica esse token antes de alterar a base de dados. As palavras-passe são guardadas só como hash
# (Argon2id), nunca em claro nem de forma reversível. Numa instalação real o servidor deve estar atrás de HTTPS para
# o token e a palavra-passe não viajarem em claro na rede.
# ------------------------------------------------------------------------------------------------------------------
def _request_token():
    """Token da sessão: cabeçalho 'Authorization: Bearer <token>' (preferido), 'X-Auth-Token', ou o corpo/args."""
    header = request.headers.get("Authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return (request.headers.get("X-Auth-Token")
            or request.args.get("token")
            or (request.get_json(silent=True) or {}).get("token") or "").strip()


def current_session(store):
    return auth.check_token(store, _request_token())


def admin_required(store):
    """(sessão, None) para um administrador autenticado; (None, resposta de erro) caso contrário."""
    sess = current_session(store)
    if sess is None:
        return None, (jsonify({"error": "Autenticação necessária", "code": "login_required"}), 401)
    if sess["role"] != "admin":
        return None, (jsonify({"error": "Apenas administradores podem editar", "code": "admin_required"}), 403)
    return sess, None


@app.route("/auth/login", methods=["POST"])
def auth_login():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    if not username or not password:
        return jsonify({"error": "Utilizador e palavra-passe são obrigatórios"}), 400
    store = Store(config.DB_PATH)
    result = auth.login(store, username, password)  # {token, username, role} ou None
    if result is None:
        return jsonify({"error": "Credenciais inválidas"}), 401
    return jsonify(result)


@app.route("/auth/logout", methods=["POST"])
def auth_logout():
    store = Store(config.DB_PATH)
    auth.revoke_token(store, _request_token())
    return jsonify({"status": "ok"})


@app.route("/auth/whoami", methods=["GET"])
def auth_whoami():
    """Quem está autenticado neste token: {role, username}. Sem token válido = guest (só leitura)."""
    store = Store(config.DB_PATH)
    sess = current_session(store)
    return jsonify(sess if sess else {"role": "guest", "username": None})


def clean_context_text(value):
    if value is None:
        return ""
    text = str(value).replace("\ufffd", "")
    return " ".join(text.split())


def fit_context_text(value, limit=11000):
    text = str(value or "")
    if len(text) <= limit:
        return text
    return text[:limit] + "\n[contexto truncado por limite de segurança]"


def ensure_manual_overrides(store):
    store.db.execute(
        """
        CREATE TABLE IF NOT EXISTS manual_overrides (
            id INTEGER PRIMARY KEY,
            doc_id INTEGER NOT NULL,
            section TEXT,
            process TEXT,
            wsd TEXT,
            wptgu TEXT,
            updated_at TEXT,
            updated_by TEXT,
            UNIQUE(doc_id, section)
        )
        """
    )
    store.commit()


def get_client_dir(client):
    # files/ITs/ guarda as ITs, não é um projeto
    if secure_filename(client) == "ITs":
        return None
    path = os.path.join(FILES_DIR, secure_filename(client))
    return path if os.path.isdir(path) else None

#def load_requirements(folder):
#    requirements={}
#    for name in sorted(os.listdir(folder)):
#        if name.lower().endswith((".json")):
#            with open(os.path.join(folder, name), encoding="utf-8") as f:
#                requirements[name] = f.read()
#    return requirements


def excel_to_dict(path):
    excel = load_workbook(path, data_only=True)
    output = {}
    for worksheet in excel.worksheets:
        rows = [row for row in worksheet.iter_rows(values_only=True) if any(col is not None for col in row)]
        if worksheet.title == "Matrix":
            output[worksheet.title] = [list(row) for row in rows]
        elif rows:
            header, *body = rows
            output[worksheet.title] = [dict(zip(header, row)) for row in body]
            
    return output
    

# ------------------------------------------------------------------------------------------------------------------
# Procura de ficheiros novos. No servidor:
#   files/<projeto>/  PDF dos clientes de cada projeto (também em subpastas);
#   files/ITs/        PDF das ITs do LEONI (e anexos) e os índices de ITs (WI_Indice / IC_Indice .xlsx).
# O servidor procura periodicamente (COMPLYAI_SCAN_MINUTES, 0 = desligado) e quando a aplicação pede (botão "Procurar
# ficheiros novos"): primeiro files/ITs/, depois o(s) projeto(s). Um ficheiro novo ou alterado é lido e analisado:
#   - PDF de cliente: engine.ingest_csr (o mesmo conteúdo já analisado não é refeito; outra versão de um documento
#     substitui a anterior e as diferenças ficam como alertas);
#   - PDF de IT: engine.ingest_it SEM a verificação dos requisitos (rápido); a IT fica "por verificar";
#   - índice de ITs: catalog.load_index (títulos de todas as ITs).
# Verificação dos requisitos com ITs novas / atualizadas (engine.reassess_for_new_its: só os requisitos que passam a ver
# outras ITs e os ligados a uma IT atualizada; pode levar de minutos a mais de uma hora): só quando a aplicação pede
# ("Verificar documentos com ITs novas") ou de noite (COMPLYAI_RECHECK_AT, por omissão 02:00; vazio = desligado), para
# uma IT nova nunca começar uma hora de trabalho na placa gráfica a meio do dia.
# Cada ficheiro visto fica na tabela scanned_files (tamanho, data, sha256, documento): só se leem de novo os ficheiros
# cujo tamanho ou data mudaram. Um trabalho de cada vez (scan_lock: a análise usa a placa gráfica); um trabalho
# interrompido (falha de energia) é retomado no seguinte.
# ------------------------------------------------------------------------------------------------------------------
SCAN_MINUTES = float(os.getenv("COMPLYAI_SCAN_MINUTES", "10"))
SCAN_FIRST_DELAY = 30            # segundos entre o arranque do servidor e a primeira procura periódica
SCAN_SKIP_DIRS = {"extracted", "paragraphs"}   # saídas do extrator Docling, não são documentos
SCAN_MAX_ATTEMPTS = 3            # um ficheiro que falha é tentado de novo nas procuras seguintes até 3 vezes
                                 # (o botão tenta sempre)
SCAN_RESULTS_CHANGED = ("new", "new version", "resumed")
ITS_DIR_NAME = "ITs"             # files/ITs/: não é um projeto
ITS_KEY = "@ITs"                 # "projeto" das ITs na tabela scanned_files
RECHECK_AT = os.getenv("COMPLYAI_RECHECK_AT", "02:00").strip()
scan_lock = threading.Lock()
scan_current = {"job_id": None, "project": None}
recheck_state = {"last_night": None}


def its_dir():
    return os.path.join(FILES_DIR, ITS_DIR_NAME)


def ensure_scanned_files(store):
    store.db.execute(
        """
        CREATE TABLE IF NOT EXISTS scanned_files (
            project TEXT NOT NULL,
            path TEXT NOT NULL,
            size INTEGER,
            mtime REAL,
            sha256 TEXT,
            doc_id INTEGER,
            result TEXT,
            error TEXT,
            attempts INTEGER DEFAULT 0,
            scanned_at TEXT,
            PRIMARY KEY(project, path)
        )
        """
    )
    # ITs carregadas pela procura e ainda não verificadas com os requisitos (kind = new / updated)
    store.db.execute(
        """
        CREATE TABLE IF NOT EXISTS pending_it_recheck (
            code TEXT PRIMARY KEY,
            doc_id INTEGER,
            kind TEXT,
            file TEXT,
            added_at TEXT
        )
        """
    )
    store.db.execute("CREATE TABLE IF NOT EXISTS server_state (key TEXT PRIMARY KEY, value TEXT)")
    store.commit()


def _sha256(path):
    import hashlib
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for block in iter(lambda: file.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def folder_files(folder, suffixes=(".pdf",)):
    folder = Path(folder)
    return [path for path in sorted(folder.rglob("*"))
            if path.is_file() and path.suffix.lower() in suffixes
            and not SCAN_SKIP_DIRS.intersection(path.relative_to(folder).parts[:-1])]


def _job_update(job_id, **values):
    if job_id:
        with processing_jobs_lock:
            processing_jobs.setdefault(job_id, {}).update(values)


def _now():
    return datetime.now(timezone.utc).isoformat()


def scan_folder(key, folder, files, process, job_id=None, force=False, label=""):
    """Lê os ficheiros novos / alterados de uma pasta com process(store, path) -> (result, doc_id). Devolve um
    resultado por ficheiro lido (os que não mudaram não aparecem)."""
    folder = Path(folder)
    store = Store()
    ensure_scanned_files(store)
    results = []
    for n, path in enumerate(files):
        rel = path.relative_to(folder).as_posix()
        stat = path.stat()
        row = store.one("SELECT * FROM scanned_files WHERE project=? AND path=?", (key, rel))
        retry = row is not None and row["result"] == "failed" and (force or (row["attempts"] or 0) < SCAN_MAX_ATTEMPTS)
        if row and row["size"] == stat.st_size and row["mtime"] == stat.st_mtime and not retry:
            continue
        sha = _sha256(path)
        if row and row["sha256"] == sha and not retry:   # só a data mudou (ficheiro copiado de novo)
            store.db.execute("UPDATE scanned_files SET size=?, mtime=? WHERE project=? AND path=?",
                             (stat.st_size, stat.st_mtime, key, rel))
            store.commit()
            continue
        attempts = ((row["attempts"] or 0) if row and row["sha256"] == sha else 0) + 1
        _job_update(job_id, current=label + rel, progress=5 + int(90 * n / max(1, len(files))))
        doc_id, error = None, None
        try:
            result, doc_id = process(store, path)
        except Exception as e:
            result, error = "failed", str(e)
            app.logger.exception("scan %s/%s failed", key, rel)
        store.db.execute(
            """
            INSERT INTO scanned_files (project, path, size, mtime, sha256, doc_id, result, error, attempts, scanned_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(project, path) DO UPDATE SET size=excluded.size, mtime=excluded.mtime,
                sha256=excluded.sha256, doc_id=COALESCE(excluded.doc_id, scanned_files.doc_id),
                result=excluded.result, error=excluded.error, attempts=excluded.attempts,
                scanned_at=excluded.scanned_at
            """,
            (key, rel, stat.st_size, stat.st_mtime, sha, doc_id, result, error, attempts, _now()),
        )
        store.commit()
        results.append({"file": label + rel, "path": str(path.resolve()), "result": result, "doc_id": doc_id,
                        "error": error})
        _job_update(job_id, results=list(results))
    return results


def _ingest_result(res):
    return {"ok": "new version" if res.get("superseded_docs") or res.get("superseded") else "new",
            "resumed": "resumed", "skipped": "already analysed"}.get(res.get("status"), str(res.get("status")))


def scan_project(client, job_id=None, force=False):
    """PDF dos clientes da pasta do projeto: new / new version / resumed (analisado), already analysed (o mesmo
    conteúdo já estava na base de dados), failed."""
    folder = get_client_dir(client)

    def process(store, path):
        res = engine.ingest_csr(store, ler_pdf(path, folder), client=client)
        result = _ingest_result(res)
        if result in SCAN_RESULTS_CHANGED and res.get("doc_id"):
            # modo inglês / português: traduz os textos novos para as duas línguas (COMPLYAI_BILINGUAL=0 desliga)
            i18n.after_processing(store, res["doc_id"])
        return result, res.get("doc_id")

    return scan_folder(client, folder, folder_files(folder), process, job_id, force)


def scan_its(job_id=None, force=False):
    """files/ITs/: índices de ITs (títulos) e PDF das ITs. Uma IT nova / atualizada é carregada sem verificar os
    requisitos e fica na lista pending_it_recheck."""
    folder = its_dir()
    if not os.path.isdir(folder):
        return []
    from complyai.catalog import load_index

    def process_index(store, path):
        try:
            n = load_index(store, path)
        except ValueError:          # folha Excel que não é um índice de ITs
            return "not an IT index", None
        return f"IT index: {n} ITs", None

    def process_it(store, path):
        # replace=True: com a MESMA versão de uma IT já carregada (o mesmo ficheiro lido de outra maneira, ou o LEONI
        # mudou o texto sem mudar a versão) a IT é substituída no mesmo documento, sem "nova versão" nem alerta
        # IT_UPDATED; com outra versão é uma nova versão normal
        res = engine.ingest_it(store, ler_pdf(path, folder), recheck=False, replace=True)
        result = "re-read (same version)" if res.get("status") == "replaced" else _ingest_result(res)
        if result == "re-read (same version)":
            store.db.execute(
                "INSERT OR REPLACE INTO pending_it_recheck (code, doc_id, kind, file, added_at) VALUES (?, ?, ?, ?, ?)",
                (res["code"], res["doc_id"], "updated", path.name, _now()))
            store.commit()
            i18n.after_processing(store)
        if result in SCAN_RESULTS_CHANGED and res.get("doc_id"):
            store.db.execute(
                "INSERT OR REPLACE INTO pending_it_recheck (code, doc_id, kind, file, added_at) VALUES (?, ?, ?, ?, ?)",
                (res["code"], res["doc_id"], "updated" if result == "new version" else "new", path.name, _now()))
            store.commit()
            i18n.after_processing(store)
        return result, res.get("doc_id")

    indexes = [p for p in folder_files(folder, (".xlsx", ".xls")) if "indice" in p.name.lower()]
    results = scan_folder(ITS_KEY, folder, indexes, process_index, job_id, force, label=ITS_DIR_NAME + "/")
    return results + scan_folder(ITS_KEY, folder, folder_files(folder), process_it, job_id, force,
                                 label=ITS_DIR_NAME + "/")


def run_scan(projects, job_id=None, force=False):
    """Uma procura: files/ITs/ e depois os projetos. Quem chama já tem scan_lock."""
    _job_update(job_id, status="processing", progress=2, results=[])
    results = []
    try:
        with processing_jobs_lock:
            scan_current.update(job_id=job_id, project=ITS_DIR_NAME)
        results += [dict(r, project=ITS_DIR_NAME) for r in scan_its(job_id, force)]
        for client in projects:
            if get_client_dir(client) is None:
                continue
            with processing_jobs_lock:
                scan_current.update(job_id=job_id, project=client)
            results += [dict(r, project=client) for r in scan_project(client, job_id, force)]
        changed = [r for r in results if r["result"] in SCAN_RESULTS_CHANGED and r["project"] != ITS_DIR_NAME]
        store = Store()
        ensure_scanned_files(store)
        _job_update(job_id, status="completed", progress=100, current=None, results=results,
                    processed=len(changed), failed=sum(r["result"] == "failed" for r in results),
                    its_pending=store.one("SELECT COUNT(*) AS n FROM pending_it_recheck")["n"],
                    doc_id=changed[-1]["doc_id"] if changed else None)
    except Exception as e:
        app.logger.exception("scan failed")
        _job_update(job_id, status="failed", progress=100, error=str(e), results=results)
    finally:
        with processing_jobs_lock:
            scan_current.update(job_id=None, project=None)
    return results


def run_recheck(job_id=None):
    """Verifica os requisitos de todos os documentos com as ITs por verificar. Quem chama já tem scan_lock."""
    _job_update(job_id, status="processing", progress=2)
    with processing_jobs_lock:
        scan_current.update(job_id=job_id, project="recheck")
    try:
        store = Store()
        ensure_scanned_files(store)
        pending = [dict(r) for r in store.q("SELECT * FROM pending_it_recheck ORDER BY added_at")]
        started = _now()
        updated = [p["code"] for p in pending if p["kind"] == "updated"]

        def progress(doc_id, i, n):
            doc = store.one("SELECT code FROM documents WHERE id=?", (doc_id,))
            _job_update(job_id, current=f"doc {doc_id} {doc['code'] if doc else ''}", progress=5 + int(90 * i / max(1, n)))

        done = engine.reassess_for_new_its(store, updated_codes=updated, progress=progress)
        for doc_id, n in done.items():
            if n:
                i18n.after_processing(store, doc_id)
        # só sai da lista o que já estava antes de começar (uma IT carregada entretanto fica para a próxima)
        store.db.execute("DELETE FROM pending_it_recheck WHERE added_at <= ?", (started,))
        store.db.execute("INSERT OR REPLACE INTO server_state (key, value) VALUES ('last_recheck', ?)", (_now(),))
        store.commit()
        _job_update(job_id, status="completed", progress=100, current=None, its=[p["code"] for p in pending],
                    requirements=sum(done.values()), documents={str(k): v for k, v in done.items()})
    except Exception as e:
        app.logger.exception("recheck failed")
        _job_update(job_id, status="failed", progress=100, error=str(e))
    finally:
        with processing_jobs_lock:
            scan_current.update(job_id=None, project=None)


def _new_job(kind, trigger, project=None):
    job_id = str(uuid.uuid4())
    with processing_jobs_lock:
        processing_jobs[job_id] = {"status": "processing", "progress": 0, "kind": kind, "project": project,
                                   "trigger": trigger}
    return job_id


def all_projects():
    return sorted(name for name in os.listdir(FILES_DIR)
                  if os.path.isdir(os.path.join(FILES_DIR, name)) and name != ITS_DIR_NAME)


def periodic_scan():
    import time
    time.sleep(SCAN_FIRST_DELAY)
    while True:
        if scan_lock.acquire(blocking=False):
            try:
                run_scan(all_projects(), _new_job("scan", "periodic"))
            except Exception:
                app.logger.exception("periodic scan failed")
            finally:
                scan_lock.release()
        time.sleep(SCAN_MINUTES * 60)


RECHECK_WINDOW_HOURS = 3   # só começa nas 3 horas a seguir a COMPLYAI_RECHECK_AT (um servidor ligado à tarde não
                           # começa logo)


def nightly_recheck():
    """À hora COMPLYAI_RECHECK_AT (hora local), uma vez por noite, se houver ITs por verificar."""
    import time
    hour, minute = (int(x) for x in RECHECK_AT.split(":"))
    while True:
        time.sleep(60)
        try:
            now = datetime.now()
            start = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if not 0 <= (now - start).total_seconds() < RECHECK_WINDOW_HOURS * 3600 \
                    or recheck_state["last_night"] == now.date():
                continue
            store = Store()
            ensure_scanned_files(store)
            if not store.one("SELECT COUNT(*) AS n FROM pending_it_recheck")["n"]:
                continue
            with scan_lock:                 # espera pela procura que estiver a correr
                recheck_state["last_night"] = now.date()
                run_recheck(_new_job("recheck", "nightly"))
        except Exception:
            app.logger.exception("nightly recheck failed")


def _start_job(kind, project, work):
    """Começa um trabalho da aplicação; se já houver um a correr devolve esse (a aplicação acompanha-o)."""
    if not scan_lock.acquire(blocking=False):
        with processing_jobs_lock:
            running = dict(scan_current)
            kind_running = processing_jobs.get(running["job_id"] or "", {}).get("kind")
        return jsonify({"status": "running", "job_id": running["job_id"], "project": running["project"],
                        "kind": kind_running}), 202
    job_id = _new_job(kind, "app", project)

    def run():
        try:
            work(job_id)
        finally:
            scan_lock.release()

    threading.Thread(target=run, daemon=True).start()
    return jsonify({"status": "accepted", "job_id": job_id, "kind": kind}), 202


@app.route("/projects/<client>/scan", methods=["POST"])
def scan_project_files(client):
    """Botão da aplicação: procura agora ficheiros novos / alterados em files/ITs/ e na pasta do projeto (e tenta de
    novo os que falharam)."""
    if get_client_dir(client) is None:
        return jsonify({"error": f"Projeto '{client}' não existe"}), 404
    return _start_job("scan", client, lambda job_id: run_scan([client], job_id, force=True))


@app.route("/projects/<client>/scan", methods=["GET"])
def scan_status(client):
    """Estado da procura para a aplicação: se está a correr e quando foi analisado pela última vez um documento deste
    projeto (a aplicação recarrega quando isto muda, também depois de uma procura periódica ou da verificação)."""
    if get_client_dir(client) is None:
        return jsonify({"error": f"Projeto '{client}' não existe"}), 404
    store = Store(config.DB_PATH)
    ensure_scanned_files(store)
    marks = ", ".join("?" for _ in SCAN_RESULTS_CHANGED)
    last = store.one(f"SELECT MAX(scanned_at) AS at FROM scanned_files WHERE project=? AND result IN ({marks})",
                     (client, *SCAN_RESULTS_CHANGED))
    recheck = store.one("SELECT value FROM server_state WHERE key='last_recheck'")
    changes = [v for v in ((last["at"] if last else None), (recheck["value"] if recheck else None)) if v]
    with processing_jobs_lock:
        running = dict(scan_current)
    return jsonify({"project": client, "running": running["project"] in (client, ITS_DIR_NAME, "recheck"),
                    "job_id": running["job_id"], "last_change": max(changes) if changes else None,
                    "scan_minutes": SCAN_MINUTES})


@app.route("/its", methods=["GET"])
def its_status():
    """ITs: as carregadas (código, título, ficheiro no servidor), as que esperam pela verificação dos requisitos e o
    estado da verificação."""
    store = Store(config.DB_PATH)
    ensure_scanned_files(store)
    its = []
    for d in store.q("SELECT id, code, title, version, source_file, ingested_at FROM documents "
                     "WHERE kind='IT' AND status='active' ORDER BY code"):
        its.append({**dict(d), "path": chat.it_file(store, d["code"], project_dir=its_dir())})
    last = store.one("SELECT value FROM server_state WHERE key='last_recheck'")
    with processing_jobs_lock:
        running = dict(scan_current)
    return jsonify({"its": its, "folder": str(Path(its_dir()).resolve()),
                    "pending": [dict(r) for r in store.q("SELECT code, kind, file, added_at FROM pending_it_recheck "
                                                         "ORDER BY added_at")],
                    "recheck_running": running["project"] == "recheck", "job_id": running["job_id"],
                    "last_recheck": last["value"] if last else None, "recheck_at": RECHECK_AT or None})


@app.route("/its/recheck", methods=["POST"])
def its_recheck():
    """Botão da aplicação "Verificar documentos com ITs novas": compara de novo os requisitos de todos os projetos
    com as ITs por verificar (pode demorar de minutos a mais de uma hora). Altera veredictos -> só administradores."""
    sess, err = admin_required(Store(config.DB_PATH))
    if err:
        return err
    return _start_job("recheck", None, run_recheck)


@app.route("/jobs/<job_id>", methods=["GET"])
def get_processing_job(job_id):
    with processing_jobs_lock:
        job = processing_jobs.get(job_id)
    if job is None:
        return jsonify({"error": "Processamento não encontrado"}), 404
    return jsonify(job)


@app.route("/projects/<client>/documents", methods=["GET"])
def get_project_documents(client):
    if get_client_dir(client) is None:
        return jsonify({"error": f"Projeto '{client}' não existe"}), 404

    store = Store(config.DB_PATH)
    all_rows = store.q(
        """
        SELECT id, kind, code, title, client, version, source_file,
               ingested_at, status
        FROM documents
        WHERE kind='CSR'
        ORDER BY ingested_at DESC, id DESC
        """
    )

    folder = Path(get_client_dir(client))
    available_files = {
        path.name.lower()
        for path in folder.rglob("*")
        if path.is_file()
    }

    name_aliases = {
        secure_filename(client).lower(),
        client.lower(),
    }
    normalized_aliases = {
        alias.replace("catterpillar", "caterpillar")
        for alias in name_aliases
    }

    rows = []
    for row in all_rows:
        source_name = (row["source_file"] or "").lower()
        db_client = (row["client"] or "").lower()
        db_aliases = {
            secure_filename(row["client"] or "").lower(),
            db_client,
        }
        db_aliases |= {
            alias.replace("catterpillar", "caterpillar")
            for alias in db_aliases
        }

        matches_project_file = (
            bool(source_name)
            and (
                source_name in available_files
                or Path(source_name).name in available_files
            )
        )
        matches_project_name = (
            bool(name_aliases.intersection(db_aliases))
            or bool(normalized_aliases.intersection(db_aliases))
        )

        if matches_project_file or matches_project_name:
            rows.append(row)

    documents = [dict(row) for row in rows]
    lang = request_lang()
    if lang:
        documents = i18n.View(store, lang).rows("documents", documents, cols=("title",))
    # caminho completo do PDF no servidor (a aplicação mostra-o ao passar o rato pelo título)
    for document in documents:
        document["path"] = chat.doc_file(store, document, project_dir=str(folder))
    return jsonify({
        "project": client,
        "documents": documents,
        "active_document_id": documents[0]["id"] if documents else None,
    })


@app.route("/projects/<client>/documents/<int:doc_id>/findings", methods=["GET"])
def get_findings(client, doc_id):
    if get_client_dir(client) is None:
        return jsonify({"error": f"Projeto '{client}' não existe"}), 404

    store = Store(config.DB_PATH)
    document = store.one("SELECT * FROM documents WHERE id=? AND kind='CSR'", (doc_id,))
    if document is None:
        return jsonify({"error": "Documento não encontrado"}), 404

    rows = store.q(
        """
        SELECT * FROM findings
        WHERE doc_id=?
        ORDER BY CASE severity
            WHEN 'high' THEN 0 WHEN 'medium' THEN 1
            WHEN 'low' THEN 2 ELSE 3 END, id DESC
        """,
        (doc_id,),
    )
    lang = request_lang()
    findings = i18n.View(store, lang).rows("findings", rows) if lang else [dict(row) for row in rows]
    return jsonify({"project": client, "doc_id": doc_id, "findings": findings})


@app.route("/projects/<client>/chat", methods=["POST"])
def chat_project(client):
    if get_client_dir(client) is None:
        return jsonify({"error": f"Projeto '{client}' não existe"}), 404

    data = request.get_json(silent=True) or {}
    message = (data.get("message") or data.get("text") or "").strip()
    if not message:
        return jsonify({"error": "Mensagem vazia"}), 400

    store = Store(config.DB_PATH)
    folder = Path(get_client_dir(client))
    available_files = {
        path.name.lower()
        for path in folder.rglob("*")
        if path.is_file()
    }
    client_aliases = {
        secure_filename(client).lower(),
        client.lower(),
    }
    client_aliases |= {
        alias.replace("catterpillar", "caterpillar")
        for alias in client_aliases
    }

    all_documents = store.q(
        """
        SELECT id, kind, code, title, client, version, source_file,
               ingested_at, status, meta_json
        FROM documents
        WHERE kind='CSR'
        ORDER BY ingested_at DESC, id DESC
        """
    )
    project_documents = []
    for document in all_documents:
        source_name = (document["source_file"] or "").lower()
        db_aliases = {
            secure_filename(document["client"] or "").lower(),
            (document["client"] or "").lower(),
        }
        db_aliases |= {
            alias.replace("catterpillar", "caterpillar")
            for alias in db_aliases
        }
        matches_file = (
            bool(source_name)
            and (
                source_name in available_files
                or Path(source_name).name in available_files
            )
        )
        matches_name = bool(client_aliases.intersection(db_aliases))
        if matches_file or matches_name:
            project_documents.append(document)

    if not project_documents:
        return jsonify({
            "answer": "Este projeto ainda não tem documentos CSR processados com contexto pesquisável.",
            "sources": [],
        })

    # O contexto que o modelo recebe (conversa, requisitos, alertas, ITs, glossário) é montado em complyai/chat.py
    try:
        return jsonify(chat.answer(store, client, project_documents, message, data.get("history") or [],
                                   project_dir=get_client_dir(client), lang=request_lang()))
    except Exception as e:
        return jsonify({
            "answer": "Não foi possível consultar o assistente local neste momento.",
            "sources": [],
            "error": str(e),
        }), 503


@app.route("/projects/<client>/documents/<int:doc_id>/matrix", methods=["PATCH"])
def patch_matrix(client, doc_id):
    if get_client_dir(client) is None:
        return jsonify({"error": f"Projeto '{client}' não existe"}), 404

    store = Store(config.DB_PATH)
    sess, err = admin_required(store)
    if err:
        return err

    data = request.get_json(silent=True) or {}
    section = (data.get("section") or "").strip()
    if not section:
        return jsonify({"error": "A secção é obrigatória"}), 400

    ensure_manual_overrides(store)
    store.db.execute(
        """
        INSERT INTO manual_overrides
            (doc_id, section, process, wsd, wptgu, updated_at, updated_by)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(doc_id, section) DO UPDATE SET
            process=excluded.process,
            wsd=excluded.wsd,
            wptgu=excluded.wptgu,
            updated_at=excluded.updated_at,
            updated_by=excluded.updated_by
        """,
        (
            doc_id,
            section,
            data.get("process"),
            data.get("wsd"),
            data.get("wptgu"),
            datetime.now(timezone.utc).isoformat(),
            sess["username"],
        ),
    )
    store.commit()
    return jsonify({"status": "ok", "doc_id": doc_id, "section": section})


@app.route("/projects/<client>/documents/<int:doc_id>/requirements/<int:req_id>", methods=["PATCH"])
def patch_requirement(client, doc_id, req_id):
    if get_client_dir(client) is None:
        return jsonify({"error": f"Projeto '{client}' não existe"}), 404

    store = Store(config.DB_PATH)
    sess, err = admin_required(store)
    if err:
        return err

    data = request.get_json(silent=True) or {}
    status = data.get("status")
    if status not in ("approved", "rejected", "pending"):
        return jsonify({"error": "Estado inválido"}), 400

    requirement = store.one(
        "SELECT * FROM requirements WHERE id=? AND doc_id=?",
        (req_id, doc_id),
    )
    if requirement is None:
        return jsonify({"error": "Requisito não encontrado"}), 404

    cols = {row[1] for row in store.db.execute("PRAGMA table_info(requirements)").fetchall()}
    if "review_status" not in cols:
        store.db.execute("ALTER TABLE requirements ADD COLUMN review_status TEXT")
    if "reviewed_at" not in cols:
        store.db.execute("ALTER TABLE requirements ADD COLUMN reviewed_at TEXT")
    if "reviewed_by" not in cols:
        store.db.execute("ALTER TABLE requirements ADD COLUMN reviewed_by TEXT")

    store.update(
        "requirements",
        req_id,
        review_status=status,
        reviewed_at=datetime.now(timezone.utc).isoformat(),
        reviewed_by=sess["username"],
    )
    for link in store.q("SELECT id FROM req_it_links WHERE req_id=?", (req_id,)):
        store.update(
            "req_it_links",
            link["id"],
            verified=1 if status == "approved" else (0 if status == "rejected" else None),
        )
    store.commit()
    return jsonify({"status": "ok", "requirement_id": req_id, "review_status": status})


@app.route("/projects/<client>/documents/<int:doc_id>/changes", methods=["PATCH"])
def patch_document_changes(client, doc_id):
    if get_client_dir(client) is None:
        return jsonify({"error": f"Projeto '{client}' não existe"}), 404

    store = Store(config.DB_PATH)
    sess, err = admin_required(store)
    if err:
        return err

    data = request.get_json(silent=True) or {}
    ensure_manual_overrides(store)
    store.db.execute(
        """
        CREATE TABLE IF NOT EXISTS document_changes (
            id INTEGER PRIMARY KEY,
            doc_id INTEGER NOT NULL,
            change_type TEXT NOT NULL,
            item_id TEXT,
            changes_json TEXT NOT NULL,
            updated_at TEXT,
            updated_by TEXT
        )
        """
    )

    now_text = datetime.now(timezone.utc).isoformat()
    updated_by = sess["username"]
    requirements = data.get("requirements") or {}
    instructions = data.get("instructions") or {}

    for item_id, raw_change in requirements.items():
        try:
            change = json.loads(raw_change) if isinstance(raw_change, str) else raw_change
        except Exception:
            change = {"value": raw_change}

        store.insert(
            "document_changes",
            doc_id=doc_id,
            change_type="requirement",
            item_id=str(item_id),
            changes_json=json.dumps(change, ensure_ascii=False),
            updated_at=now_text,
            updated_by=updated_by,
        )

        try:
            requirement_id = int(item_id)
            requirement = store.one(
                "SELECT id FROM requirements WHERE id=? AND doc_id=?",
                (requirement_id, doc_id),
            )
            if requirement and isinstance(change, dict) and change.get("requirement"):
                cols = {
                    row[1]
                    for row in store.db.execute(
                        "PRAGMA table_info(requirements)"
                    ).fetchall()
                }
                if "reviewed_at" not in cols:
                    store.db.execute(
                        "ALTER TABLE requirements ADD COLUMN reviewed_at TEXT"
                    )
                if "reviewed_by" not in cols:
                    store.db.execute(
                        "ALTER TABLE requirements ADD COLUMN reviewed_by TEXT"
                    )
                old_statement = store.one(
                    "SELECT statement FROM requirements WHERE id=?", (requirement_id,))["statement"]
                store.update(
                    "requirements",
                    requirement_id,
                    statement=change["requirement"],
                    reviewed_at=now_text,
                    reviewed_by=updated_by,
                    edited_by=updated_by,      # a reassess não sobrepõe uma correção humana (engine._protected_req_ids)
                    edited_at=now_text,
                )
                auth.record_edit(store, updated_by, "requirements", requirement_id, "statement",
                                 old_statement, change["requirement"])
        except Exception:
            pass

    for item_id, raw_change in instructions.items():
        try:
            change = json.loads(raw_change) if isinstance(raw_change, str) else raw_change
        except Exception:
            change = {"value": raw_change}

        store.insert(
            "document_changes",
            doc_id=doc_id,
            change_type="instruction",
            item_id=str(item_id),
            changes_json=json.dumps(change, ensure_ascii=False),
            updated_at=now_text,
            updated_by=updated_by,
        )

    store.commit()
    return jsonify({
        "status": "ok",
        "doc_id": doc_id,
        "requirements_saved": len(requirements),
        "instructions_saved": len(instructions),
    })


@app.route("/projects/<client>/documents/<int:doc_id>/conflict-resolutions", methods=["PATCH"])
def patch_conflict_resolutions(client, doc_id):
    if get_client_dir(client) is None:
        return jsonify({"error": f"Projeto '{client}' não existe"}), 404

    store = Store(config.DB_PATH)
    sess, err = admin_required(store)
    if err:
        return err

    data = request.get_json(silent=True) or {}
    resolutions = data.get("resolutions") or []
    if not isinstance(resolutions, list):
        return jsonify({"error": "Formato de resoluções inválido"}), 400

    cols = {row[1] for row in store.db.execute("PRAGMA table_info(findings)").fetchall()}
    if "resolution" not in cols:
        store.db.execute("ALTER TABLE findings ADD COLUMN resolution TEXT")
    if "resolved_at" not in cols:
        store.db.execute("ALTER TABLE findings ADD COLUMN resolved_at TEXT")
    if "resolved_by" not in cols:
        store.db.execute("ALTER TABLE findings ADD COLUMN resolved_by TEXT")

    store.db.execute(
        """
        CREATE TABLE IF NOT EXISTS document_changes (
            id INTEGER PRIMARY KEY,
            doc_id INTEGER NOT NULL,
            change_type TEXT NOT NULL,
            item_id TEXT,
            changes_json TEXT NOT NULL,
            updated_at TEXT,
            updated_by TEXT
        )
        """
    )

    now_text = datetime.now(timezone.utc).isoformat()
    updated_by = sess["username"]
    saved = 0
    for resolution in resolutions:
        if not isinstance(resolution, dict):
            continue
        text = (resolution.get("resolution") or "").strip()
        if not text:
            continue

        finding_id = resolution.get("finding_id")
        if finding_id is not None:
            try:
                finding = store.one(
                    "SELECT id FROM findings WHERE id=? AND doc_id=?",
                    (int(finding_id), doc_id),
                )
                if finding:
                    store.update(
                        "findings",
                        int(finding_id),
                        resolution=text,
                        resolved_at=now_text,
                        resolved_by=updated_by,
                        status="resolved",
                    )
            except Exception:
                pass

        store.insert(
            "document_changes",
            doc_id=doc_id,
            change_type="conflict_resolution",
            item_id=str(resolution.get("section") or finding_id or saved),
            changes_json=json.dumps(resolution, ensure_ascii=False),
            updated_at=now_text,
            updated_by=updated_by,
        )
        saved += 1

    store.commit()
    return jsonify({"status": "ok", "doc_id": doc_id, "resolutions_saved": saved})


# ------------------------------------------------------------------------------------------------------------------
# Edição dos dados canónicos (complyai/editing.py), só para administradores. O que o administrador altera é escrito na
# própria base de dados do servidor (fica "sincronizado"), registado no histórico de edições com o nome de quem editou,
# e marca a linha como editada à mão -> uma reanálise posterior não a volta a escrever (engine._protected_req_ids).
# ------------------------------------------------------------------------------------------------------------------
@app.route("/projects/<client>/edit/requirement/<int:req_id>", methods=["PATCH"])
def edit_requirement_data(client, req_id):
    if get_client_dir(client) is None:
        return jsonify({"error": f"Projeto '{client}' não existe"}), 404
    store = Store(config.DB_PATH)
    sess, err = admin_required(store)
    if err:
        return err
    data = request.get_json(silent=True) or {}
    fields = {k: v for k, v in data.items() if k in editing.REQ_FIELDS}
    try:
        row = editing.edit_requirement(store, sess["username"], req_id, fields)
    except editing.EditError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"status": "ok", "requirement": dict(row)})


@app.route("/projects/<client>/edit/link/<int:link_id>", methods=["PATCH"])
def edit_link_verdict(client, link_id):
    """Editar o veredicto / ação / explicação de uma ligação requisito-IT (a célula da matriz). Ao mudar o veredicto,
    o alerta (conflito / lacuna / IT mais exigente) mostrado na aplicação é acertado em conformidade, sem LLM."""
    if get_client_dir(client) is None:
        return jsonify({"error": f"Projeto '{client}' não existe"}), 404
    store = Store(config.DB_PATH)
    sess, err = admin_required(store)
    if err:
        return err
    data = request.get_json(silent=True) or {}
    try:
        row = editing.edit_link(store, sess["username"], link_id, verdict=data.get("verdict"),
                                action=data.get("action"), explanation=data.get("explanation"))
    except editing.EditError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"status": "ok", "link": dict(row)})


@app.route("/projects/<client>/edit/finding/<int:finding_id>", methods=["PATCH"])
def edit_finding_data(client, finding_id):
    if get_client_dir(client) is None:
        return jsonify({"error": f"Projeto '{client}' não existe"}), 404
    store = Store(config.DB_PATH)
    sess, err = admin_required(store)
    if err:
        return err
    data = request.get_json(silent=True) or {}
    fields = {k: v for k, v in data.items() if k in editing.FINDING_FIELDS}
    try:
        row = editing.edit_finding(store, sess["username"], finding_id, fields)
    except editing.EditError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"status": "ok", "finding": dict(row)})


@app.route("/projects/<client>/edit/section-it", methods=["POST", "DELETE"])
def edit_section_it(client):
    """Adicionar (POST) ou remover (DELETE) o mapeamento de uma IT a uma secção da matriz, ou uma exclusão."""
    if get_client_dir(client) is None:
        return jsonify({"error": f"Projeto '{client}' não existe"}), 404
    store = Store(config.DB_PATH)
    sess, err = admin_required(store)
    if err:
        return err
    data = request.get_json(silent=True) or {}
    user = sess["username"]
    try:
        if request.method == "POST":
            if data.get("exclude"):
                editing.add_exclusion(store, user, int(data["doc_id"]), data["section"], data["it_code"],
                                      reason=data.get("reason") or "excluded by admin")
            else:
                editing.add_section_it(store, user, int(data["doc_id"]), data["section"], data["it_code"],
                                       reason=data.get("reason") or "added by admin")
        else:  # DELETE
            if data.get("exclude"):
                editing.remove_exclusion(store, user, int(data["doc_id"]), data["section"], data["it_code"])
            elif data.get("row_id") is not None:
                editing.remove_section_it(store, user, int(data["row_id"]))
            else:
                return jsonify({"error": "Falta row_id (ou exclude + doc_id/section/it_code)"}), 400
    except (editing.EditError, KeyError, ValueError) as exc:
        return jsonify({"error": f"Pedido inválido: {exc}"}), 400
    return jsonify({"status": "ok"})


@app.route("/projects/<client>/edits", methods=["GET"])
def get_edits(client):
    """Histórico de edições (só administradores)."""
    store = Store(config.DB_PATH)
    sess, err = admin_required(store)
    if err:
        return err
    limit = request.args.get("limit", default=100, type=int)
    return jsonify({"edits": [dict(r) for r in editing.recent_edits(store, limit)]})


@app.route("/projects/<client>/documents/<int:doc_id>/refresh", methods=["POST"])
def refresh_document(client, doc_id):
    if get_client_dir(client) is None:
        return jsonify({"error": f"Projeto '{client}' não existe"}), 404

    store = Store(config.DB_PATH)
    sess, err = admin_required(store)
    if err:
        return err

    document = store.one("SELECT * FROM documents WHERE id=? AND kind='CSR'", (doc_id,))
    if document is None:
        return jsonify({"error": "Documento não encontrado"}), 404

    job_id = str(uuid.uuid4())

    def refresh():
        try:
            with processing_jobs_lock:
                processing_jobs[job_id] = {"status": "processing", "progress": 10}
            folder = get_client_dir(client)
            pdf_path = Path(folder) / (document["source_file"] or "")
            if not pdf_path.exists():
                possible = [
                    path for path in Path(folder).glob("*")
                    if path.is_file() and path.suffix.lower() == ".pdf"
                ]
                if not possible:
                    raise RuntimeError("Ficheiro PDF original não encontrado")
                pdf_path = possible[0]

            parsed = ler_pdf(pdf_path, folder)
            with processing_jobs_lock:
                processing_jobs[job_id]["progress"] = 70
            store = Store()
            res = engine.ingest_csr(store, parsed, client=client)
            with processing_jobs_lock:
                processing_jobs[job_id]["progress"] = 90
            i18n.after_processing(store, res["doc_id"])
            with processing_jobs_lock:
                processing_jobs[job_id].update({
                    "status": "completed",
                    "progress": 100,
                    "doc_id": res["doc_id"],
                    "result": res["status"],
                })
        except Exception as e:
            with processing_jobs_lock:
                processing_jobs[job_id].update({
                    "status": "failed",
                    "progress": 100,
                    "error": str(e),
                })

    threading.Thread(target=refresh, daemon=True).start()
    return jsonify({"status": "accepted", "job_id": job_id}), 202
    


@app.route("/files/<client>/matrix/<int:doc_id>", methods=["GET", "POST"])
def get_matrix(client, doc_id):
    if get_client_dir(client) is None:
        return jsonify({"error": f"Cliente {client} não existe"}), 404
    
    as_json = request.args.get("format") == "json"
    
    #requirements = load_requirements(files_folder)
    
    with tempfile.TemporaryDirectory() as temp:
        output = os.path.join(temp, "matrix.xlsx")
        
        try:
            store = Store(config.DB_PATH)
            # JSON (ecrã da aplicação): nomes das folhas, cabeçalhos e estados ficam em inglês, que é como a
            # aplicação os lê; só o conteúdo muda de língua. Excel descarregado: tudo na língua pedida.
            export_matrix(store, doc_id, output, lang=request_lang(), labels=not as_json)
        except ValueError as e:
            return jsonify({"error": str(e)}), 404
        except Exception as e:
            return jsonify({"error": f"Falha ao gerar matriz."}), 404
    
        if as_json:
            matrix_data = excel_to_dict(output)
            store = Store(config.DB_PATH)
            ensure_manual_overrides(store)
            overrides = store.q(
                "SELECT section, process, wsd, wptgu FROM manual_overrides WHERE doc_id=?",
                (doc_id,),
            )
            if overrides:
                override_map = {row["section"]: row for row in overrides}
                matrix_rows = matrix_data.get("Matrix", [])
                for row in matrix_rows:
                    if not isinstance(row, list) or len(row) < 10:
                        continue
                    section = str(row[1] or "")
                    override = override_map.get(section)
                    if override:
                        row[4] = override["process"] or row[4]
                        row[6] = override["wsd"] or row[6]
                        row[9] = override["wptgu"] or row[9]
            # Estados / gravidades ficam em inglês no JSON (a aplicação lê-os pelo nome): a aplicação mostra-os
            # com este mapa na língua pedida ({} em inglês)
            lang = request_lang()
            value_labels = {en: tr[lang] for en, tr in i18n.LABELS.items() if lang in tr and len(en) <= 40}
            # Caminhos no servidor para o rato: cada código de IT escrito na matriz (tal como está escrito; "" = o
            # LEONI não forneceu o ficheiro, só o título está no índice) e o PDF do próprio documento
            texts = [cell for sheet in matrix_data.values() for row in sheet
                     for cell in (row if isinstance(row, list) else row.values()) if isinstance(cell, str)]
            project_dir = get_client_dir(client)
            document = store.one("SELECT id, source_file FROM documents WHERE id=?", (doc_id,))
            return jsonify({"client": client, "doc_id": doc_id, "matrix": matrix_data,
                            "value_labels": value_labels,
                            "file_paths": chat.file_mentions(store, texts, project_dir),
                            "document_path": chat.doc_file(store, document, project_dir)})
        
        with open(output, "rb") as file:
                data = io.BytesIO(file.read())
            
        return send_file(data, mimetype=XLSX_MIME, as_attachment=True, download_name=f"Matriz_{client}_{doc_id}"
                         f"{'_PT' if request_lang() == 'pt' else ''}.xlsx")

### Get list of projects and handle selected project
@app.route("/projects", methods=["GET"])
def get_projects():

    if not os.path.isdir(FILES_DIR):
        return jsonify({"projects": []})

    projects = []

    for name in os.listdir(FILES_DIR):

        path = os.path.join(FILES_DIR, name)

        if os.path.isdir(path) and name != ITS_DIR_NAME:
            projects.append(name)

    projects.sort()

    return jsonify({
        "projects": projects
})

@app.route("/projects/<client>/download", methods=["GET"])
def download_project(client):

    folder = get_client_dir(client)

    if folder is None:
        return jsonify({
            "error": "Projeto não encontrado"
        }), 404

    folder_path = Path(folder).resolve()

    memory_file = io.BytesIO()

    with zipfile.ZipFile(
        memory_file,
        "w",
        compression=zipfile.ZIP_DEFLATED
    ) as archive:

        for file_path in folder_path.rglob("*"):

            if not file_path.is_file():
                continue

            resolved_file = file_path.resolve()

            try:
                relative_path = resolved_file.relative_to(folder_path)
            except ValueError:
                continue

            if relative_path.as_posix() == "last_loaded.json":
                continue

            archive.write(
                resolved_file,
                arcname=file_path.relative_to(folder_path)
            )

    memory_file.seek(0)

    return send_file(
        memory_file,
        mimetype="application/zip",
        as_attachment=True,
        download_name=f"{client}.zip"
    )

@app.route("/projects/<client>/loaded", methods=["POST"])
def project_loaded(client):

    folder = get_client_dir(client)

    if folder is None:
        return jsonify({
            "error": "Projeto não encontrado"
        }), 404

    # Hora oficial do servidor
    loaded_at = datetime.now(timezone.utc).isoformat()

    record = {
        "project": client,
        "loaded_at": loaded_at
    }

    record_path = os.path.join(
        folder,
        "last_loaded.json"
    )

    with open(
        record_path,
        "w",
        encoding="utf-8"
    ) as file:

        json.dump(
            record,
            file,
            ensure_ascii=False,
            indent=4
        )

    return jsonify({
        "status": "ok",
        "project": client,
        "loaded_at": loaded_at
    })



def tls_context():
    """Return (cert_path, key_path) when a TLS certificate is configured and present, else None (plain HTTP).
    HTTPS encrypts the admin password and login token in transit; without certs the server is HTTP, safe only
    on localhost. Make a dev certificate with `python tools/make_dev_cert.py`."""
    if not config.TLS_ENABLED:
        return None
    return (str(config.TLS_CERT), str(config.TLS_KEY))


def run_server():
    llm.check()
    if SCAN_MINUTES > 0:
        threading.Thread(target=periodic_scan, daemon=True).start()
    if RECHECK_AT:
        threading.Thread(target=nightly_recheck, daemon=True).start()
    ssl_ctx = tls_context()
    scheme = "https" if ssl_ctx else "http"
    print(f"ComplyAI server on {scheme}://localhost:{PORT}"
          + ("" if ssl_ctx else "  (plain HTTP -- safe only on localhost; see tools/make_dev_cert.py)"),
          flush=True)
    app.run(host="0.0.0.0", port=PORT, debug=False, use_reloader=False, ssl_context=ssl_ctx)

#threading.Thread(target=run_server, daemon=True).start()

if __name__ == "__main__":
    run_server()


### "Client" Side - Send Messages

#session = requests.Session()
#session.trust_env = False  # ignora proxies do sistema

#while True:
#    text = input("Mensagem (ou 'out'): ")
#    if text.lower() == "out":
#        break
#    try:
#        r = session.post(URL, json={"texto": text}, timeout=5)
#        print("Resposta:", r.json()["resposta"])
#    except requests.RequestException as e:
#        print("Falha ao enviar:", e)