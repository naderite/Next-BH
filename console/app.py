"""
Console Next-BH: one local interface for the whole project.

Review of every draft (agent and wave-3 pilot) with its sources and next-best-action
decision, RL policy playground, agent and wave-3 generation jobs, pipeline status, decision
events and recommendation API data. It aggregates the existing services; decisions are
recorded with agent/utils/draft_review.record_draft_decision (atomic, 409 on a second one).

    uvicorn console.app:app --host 127.0.0.1 --port 8500    (or: python scripts/nextbh.py up)
"""

import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional

import requests
from bson import ObjectId
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from pymongo import MongoClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "agent") not in sys.path:
    sys.path.append(str(ROOT / "agent"))

from mlops.common.events import OUTBOX_COLLECTION, EventPublisher, kafka_producer  # noqa: E402
from mlops.feedback.verdict_relay import relay_verdicts  # noqa: E402
from utils.draft_review import record_draft_decision  # noqa: E402

MONGO_URI = os.getenv("MONGODB_URI", "mongodb://localhost:27017/BH")
API_URL = os.getenv("RECO_API_URL", "http://localhost:8083").rstrip("/")
POLICY_URL = os.getenv("POLICY_SERVICE_URL", "http://localhost:8010").rstrip("/")
OLLAMA_URL = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
CHROMA_URL = f"http://{os.getenv('CHROMA_HOST', 'localhost')}:{os.getenv('CHROMA_PORT', '8000')}"
KAFKA = os.getenv("KAFKA_BOOTSTRAP_SERVERS", "localhost:9092")
ARTIFACTS = Path(os.getenv("ARTIFACT_ROOT", ROOT / "artifacts"))
LLM_MODEL = os.getenv("NEXTBH_LLM_MODEL", "gemma3n:e4b")
RUN_DIR = ROOT / ".run"

STAGE_DB = re.compile(r"bh_review_stage_[0-9a-f]{24}")
CATALOG = ROOT / "scripts" / "fixtures" / "wave3-catalog.json"
CATALOG_SHA256 = "d121baca9ecb41d985e4a1d30372253c1a87ed8f7dff72f31c6c264832ffe1e2"  # STAGING_PILOT.md
OPPORTUNITY_ROUTES = ["recommend_pm", "recommend_pp", "facture_pm", "facture_pp",
                      "renouvellement_pm", "renouvellement_pp"]

app = FastAPI(title="Console Next-BH", version="1.0")
_mongo: Optional[MongoClient] = None


def mongo() -> MongoClient:
    global _mongo
    if _mongo is None:
        _mongo = MongoClient(MONGO_URI, serverSelectionTimeoutMS=3000)
    return _mongo


def main_db():
    return mongo().get_database()


def review_db(name: str):
    if name != main_db().name and not STAGE_DB.fullmatch(name):
        raise HTTPException(400, "Base de revue inconnue")
    return mongo()[name]


def jsonable(value):
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)  # MongoDB stores UTC
        return value.isoformat()
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [jsonable(v) for v in value]
    return value


def http_json(url: str, timeout: float = 3.0):
    r = requests.get(url, timeout=timeout)
    r.raise_for_status()
    return r.json()


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def read_history(path: Path, limit: int = 10):
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return [json.loads(line) for line in lines[-limit:]][::-1]


# ---------------------------------------------------------------- page

STATIC = Path(__file__).with_name("static")
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/health")
def health():
    return {"ok": True}


# ---------------------------------------------------------------- overview

def _check(name, url, probe):
    try:
        return {"name": name, "url": url, "ok": True, "detail": probe()}
    except Exception as e:  # any failure means the service is not usable
        return {"name": name, "url": url, "ok": False, "detail": type(e).__name__}


def _port_open(host: str, port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


@app.get("/api/status")
def status():
    def mongo_probe():
        main_db().command("ping")
        return f"base {main_db().name}"

    def kafka_probe():
        host, port = KAFKA.split(":")
        if not _port_open(host, int(port)):
            raise ConnectionError
        return KAFKA

    services = [
        _check("API de recommandation", f"{API_URL}/docs", lambda: http_json(f"{API_URL}/")["status"]),
        _check("Service de décision RL", f"{POLICY_URL}/docs",
               lambda: http_json(f"{POLICY_URL}/health")["model_version"]),
        _check("Ollama (LLM)", OLLAMA_URL,
               lambda: ", ".join(m["name"] for m in http_json(f"{OLLAMA_URL}/api/tags")["models"])),
        _check("ChromaDB", CHROMA_URL, lambda: http_json(f"{CHROMA_URL}/api/v2/version")),
        _check("MongoDB", MONGO_URI, mongo_probe),
        _check("Kafka", KAFKA, kafka_probe),
    ]
    counts = {"pending": 0, "validated": 0, "rejected": 0}
    try:
        for db in _review_dbs():
            for key in counts:
                counts[key] += db.messages.count_documents({"sender": "ai", "status": key})
    except Exception:
        pass
    rag = read_json(ARTIFACTS / "rag" / "latest.json")
    rl = read_json(ARTIFACTS / "rl" / "latest.json")
    return {
        "services": services,
        "drafts": counts,
        "rag": rag and {"version": rag["version"], "metrics": rag.get("test_report", {}),
                        "embedding_model": rag.get("embedding_model"), "chunks": rag.get("chunk_count")},
        "rl": rl and {"version": rl["version"], "algorithm": rl.get("algorithm"),
                      "champion": rl.get("eval_report", {}).get("champion"),
                      "returns": {k: v.get("mean_return") for k, v in
                                  rl.get("eval_report", {}).get("challenger", {}).items()}},
        "tools": {
            "Swagger · API de recommandation": f"{API_URL}/docs",
            "Swagger · Service de décision": f"{POLICY_URL}/docs",
            "mongo-express": "http://127.0.0.1:8081",
            "AKHQ (Kafka)": "http://127.0.0.1:8090",
            "Zipkin (traces)": "http://127.0.0.1:9411",
        },
    }


# ---------------------------------------------------------------- review

def _review_dbs():
    client = mongo()
    names = [main_db().name] + sorted(n for n in client.list_database_names() if STAGE_DB.fullmatch(n))
    return [client[n] for n in names]


def _client_of(db, message) -> Optional[Dict]:
    conversation = db.conversations.find_one({"_id": message.get("conversation_id")})
    if not conversation:
        return None
    client = db.clients.find_one({"_id": conversation.get("client_id")})
    if not client:
        return None
    return {"name": client.get("company_name") or
            f"{client.get('first_name', '')} {client.get('last_name', '')}".strip(),
            "email": client.get("email"), "type": client.get("client_type"),
            "conversation_status": conversation.get("status")}


def _draft(db, message, source):
    out = jsonable({k: message.get(k) for k in (
        "_id", "subject", "body", "status", "created_at", "reviewed_by", "reviewed_at",
        "argumentation", "decision", "recommendation_outcome", "recommendation_product",
        "recommendation_sources", "catalog_revision", "staging_case_id", "recommendation_model")})
    out["id"] = out.pop("_id")
    out["db"] = db.name
    out["source"] = source
    if source == "agent":
        out["client"] = _client_of(db, message)
    return out


@app.get("/api/messages")
def messages():
    drafts = []
    main = main_db().name
    for db in _review_dbs():
        source = "agent" if db.name == main else "vague3"
        order = ("created_at", -1) if source == "agent" else ("staging_case_id", 1)
        for message in db.messages.find({"sender": "ai"}).sort(*order).limit(200):
            drafts.append(_draft(db, message, source))
    return drafts


class Decision(BaseModel):
    decision: str
    reviewer: str


@app.post("/api/messages/{db_name}/{message_id}/decision")
def decide(db_name: str, message_id: str, body: Decision):
    db = review_db(db_name)
    try:
        updated = record_draft_decision(db.messages, message_id, body.decision, body.reviewer.strip())
    except ValueError as e:
        raise HTTPException(400, str(e))
    if updated is None:
        raise HTTPException(409, "Ce brouillon a déjà reçu une décision.")
    source = "agent" if db.name == main_db().name else "vague3"
    return _draft(db, updated, source)


# ---------------------------------------------------------------- RL policy and API data

@app.post("/api/policy/act")
def policy_act(payload: dict):
    try:
        r = requests.post(f"{POLICY_URL}/policy/act", json=payload, timeout=10)
    except requests.RequestException as e:
        raise HTTPException(502, f"Service de décision indisponible ({type(e).__name__})")
    if r.status_code >= 400:
        raise HTTPException(r.status_code, r.json().get("detail", r.text))
    return r.json()


@app.get("/api/opportunities/{route}")
def opportunity(route: str):
    if route not in OPPORTUNITY_ROUTES:
        raise HTTPException(404, "Route inconnue")
    try:
        r = requests.get(f"{API_URL}/{route}/", timeout=10)
    except requests.RequestException as e:
        raise HTTPException(502, f"API de recommandation indisponible ({type(e).__name__})")
    if r.status_code >= 400:
        raise HTTPException(r.status_code, r.json().get("detail", r.text))
    return r.json()


# ---------------------------------------------------------------- pipelines

@app.get("/api/pipelines")
def pipelines():
    reports = sorted((ARTIFACTS / "rl" / "reports").glob("rl-*.json"))
    return {
        "rag": {"latest": read_json(ARTIFACTS / "rag" / "latest.json"),
                "last_run": read_json(ARTIFACTS / "rag" / "reports" / "last_run.json"),
                "history": read_history(ARTIFACTS / "rag" / "history.jsonl")},
        "rl": {"latest": read_json(ARTIFACTS / "rl" / "latest.json"),
               "last_run": read_json(ARTIFACTS / "rl" / "reports" / "last_run.json"),
               "report": read_json(reports[-1]) if reports else None,
               "history": read_history(ARTIFACTS / "rl" / "history.jsonl")},
    }


# ---------------------------------------------------------------- events

@app.get("/api/events")
def events():
    rows = main_db()[OUTBOX_COLLECTION].find().sort("created_at", -1).limit(100)
    return [jsonable({"event_id": r["_id"], "status": r.get("status"), "attempts": r.get("attempts", 0),
                      **{k: r.get("payload", {}).get(k) for k in (
                          "event_type", "decision_id", "action", "admin_verdict", "model_version",
                          "timestamp", "fallback")}}) for r in rows]


@app.post("/api/events/relay")
def relay():
    try:
        producer = kafka_producer(KAFKA)
    except Exception:
        producer = None  # events stay in the outbox
    publisher = EventPublisher(main_db()[OUTBOX_COLLECTION], "decision_events", producer)
    verdicts = relay_verdicts(main_db().messages, publisher)
    resent = publisher.relay_outbox()
    return {"verdicts": verdicts, "resent": resent, "kafka": producer is not None}


# ---------------------------------------------------------------- jobs

JOBS: Dict[str, Dict] = {}
JOB_LOCK = threading.Lock()


def _job_env():
    env = dict(os.environ)
    env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8", NEXTBH_USE_ORCHESTRATOR="true",
               NEXTBH_POLICY_MODE="active", NEXTBH_PUBLISH_EVENTS="true")
    rag_latest = ARTIFACTS / "rag" / "latest.json"
    if rag_latest.exists():
        env.setdefault("RAG_INDEX_MANIFEST", str(rag_latest))
    return env


def _run_job(name: str, log_path: Path):
    job = JOBS[name]
    with open(log_path, "w", encoding="utf-8", errors="replace") as log:
        try:
            if name == "agent":
                commands = [([sys.executable, "app.py", "--once"], ROOT / "agent")]
            else:
                log.write(f"Chargement de {LLM_MODEL} dans Ollama...\n")
                log.flush()
                tags = http_json(f"{OLLAMA_URL}/api/tags", timeout=10)["models"]
                digest = next((m["digest"] for m in tags if m["name"] == LLM_MODEL), None)
                if not digest:
                    raise RuntimeError(f"{LLM_MODEL} absent d'Ollama : python scripts/nextbh.py models")
                requests.post(f"{OLLAMA_URL}/api/generate", timeout=1200, json={
                    "model": LLM_MODEL, "prompt": "OK", "stream": False, "keep_alive": "30m"})
                for old in [n for n in mongo().list_database_names() if STAGE_DB.fullmatch(n)]:
                    mongo().drop_database(old)
                    log.write(f"Ancienne série de cas supprimée : {old}\n")
                db_name = f"bh_review_stage_{secrets.token_hex(12)}"
                port = re.search(r":(\d+)", MONGO_URI.split("//", 1)[1])
                commands = [([sys.executable, "-B", "scripts/run_staging_recommendations.py",
                              "--mongo-port", port.group(1) if port else "27017", "--db", db_name,
                              "--catalog", str(CATALOG), "--catalog-sha256", CATALOG_SHA256,
                              "--ollama-url", OLLAMA_URL.replace("localhost", "127.0.0.1"),
                              "--ollama-digest", digest], ROOT)]
            for cmd, cwd in commands:
                log.write("$ " + " ".join(cmd) + "\n")
                log.flush()
                code = subprocess.call(cmd, cwd=cwd, env=_job_env(), stdout=log, stderr=subprocess.STDOUT)
                job["exit_code"] = code
                if code != 0:
                    break
        except Exception as e:
            log.write(f"\nÉchec : {e}\n")
            job["exit_code"] = 1
    job["state"] = "finished"
    job["finished_at"] = datetime.now(timezone.utc).isoformat()


@app.post("/api/jobs/{name}")
def start_job(name: str):
    if name not in ("agent", "wave3"):
        raise HTTPException(404, "Tâche inconnue")
    with JOB_LOCK:
        if JOBS.get(name, {}).get("state") == "running":
            raise HTTPException(409, "Cette tâche est déjà en cours.")
        RUN_DIR.mkdir(exist_ok=True)
        log_path = RUN_DIR / f"console_{name}.log"
        JOBS[name] = {"state": "running", "started_at": datetime.now(timezone.utc).isoformat(),
                      "log": str(log_path), "exit_code": None}
        threading.Thread(target=_run_job, args=(name, log_path), daemon=True).start()
    return job_status(name)


@app.get("/api/jobs/{name}")
def job_status(name: str):
    job = JOBS.get(name)
    if not job:
        return {"state": "idle", "log": ""}
    try:
        tail = Path(job["log"]).read_text(encoding="utf-8", errors="replace").splitlines()[-80:]
    except OSError:
        tail = []
    return {**{k: v for k, v in job.items() if k != "log"}, "log": "\n".join(tail)}
