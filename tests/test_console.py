"""Console API on an in-memory MongoDB stand-in (no services needed)."""

import copy
from datetime import datetime, timezone

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

from console import app as console


class Cursor(list):
    def sort(self, key, direction=1):
        return Cursor(sorted(self, key=lambda d: d.get(key) or "", reverse=direction == -1))

    def limit(self, n):
        return Cursor(self[:n])


def _match(doc, query):
    return all(doc.get(k) == v for k, v in query.items())


class Collection:
    def __init__(self, docs=()):
        self.docs = [copy.deepcopy(d) for d in docs]

    def find(self, query=None):
        return Cursor(copy.deepcopy(d) for d in self.docs if _match(d, query or {}))

    def find_one(self, query):
        return next((copy.deepcopy(d) for d in self.docs if _match(d, query)), None)

    def count_documents(self, query):
        return len(self.find(query))

    def find_one_and_update(self, query, update, return_document=None):
        for d in self.docs:
            if _match(d, query):
                d.update(update.get("$set", {}))
                for k in update.get("$currentDate", {}):
                    d[k] = datetime.now(timezone.utc)
                return copy.deepcopy(d)
        return None


class Database(dict):
    def __init__(self, name, **collections):
        super().__init__(collections)
        self.name = name

    def __getattr__(self, item):
        return self.setdefault(item, Collection())

    def __getitem__(self, item):
        return self.setdefault(item, Collection())

    def command(self, _):
        return {"ok": 1}


class Mongo:
    def __init__(self, *dbs):
        self.dbs = {db.name: db for db in dbs}

    def get_database(self):
        return self.dbs["BH"]

    def list_database_names(self):
        return list(self.dbs)

    def __getitem__(self, name):
        return self.dbs[name]


CLIENT_ID, CONV_ID, AGENT_MSG, STAGE_MSG = ObjectId(), ObjectId(), ObjectId(), ObjectId()
STAGE = "bh_review_stage_" + "a" * 24


@pytest.fixture
def client(monkeypatch):
    bh = Database(
        "BH",
        clients=Collection([{"_id": CLIENT_ID, "company_name": "Agriculture Tech", "email": "a@b.tn"}]),
        conversations=Collection([{"_id": CONV_ID, "client_id": CLIENT_ID, "status": "nouvelle_opportunite"}]),
        messages=Collection([
            {"_id": AGENT_MSG, "sender": "ai", "status": "pending", "subject": "Proposition",
             "body": "Bonjour", "conversation_id": CONV_ID, "created_at": datetime(2026, 11, 25),
             "decision": {"action": "recommend_product", "model_version": "rl-1"}},
            {"_id": ObjectId(), "sender": "client", "status": "validated", "body": "Merci"},
        ]),
    )
    stage = Database(STAGE, messages=Collection([
        {"_id": STAGE_MSG, "sender": "ai", "status": "pending", "staging_case_id": "CLEAR-01",
         "recommendation_outcome": "recommended", "recommendation_product": "Synthetic Fleet Cover",
         "recommendation_sources": [{"id": "fleet-vehicles", "excerpt": "..."}]},
    ]))
    fake = Mongo(bh, stage, Database("admin"))
    monkeypatch.setattr(console, "mongo", lambda: fake)
    return TestClient(console.app)


def test_page_and_messages_from_agent_and_wave3(client):
    assert client.get("/").status_code == 200
    drafts = client.get("/api/messages").json()
    assert {d["source"] for d in drafts} == {"agent", "vague3"}
    agent = next(d for d in drafts if d["source"] == "agent")
    assert agent["client"]["name"] == "Agriculture Tech"
    assert agent["decision"]["action"] == "recommend_product"
    assert agent["created_at"].endswith("+00:00")  # naive MongoDB dates are UTC
    assert all(d["id"] != "client" for d in drafts)  # client messages are not drafts


def test_decision_is_recorded_once(client):
    url = f"/api/messages/{STAGE}/{STAGE_MSG}/decision"
    first = client.post(url, json={"decision": "validated", "reviewer": "Asma"})
    assert first.status_code == 200
    assert first.json()["status"] == "validated" and first.json()["reviewed_by"] == "Asma"
    second = client.post(url, json={"decision": "rejected", "reviewer": "Asma"})
    assert second.status_code == 409


def test_decision_input_is_validated(client):
    bad_db = client.post(f"/api/messages/admin/{STAGE_MSG}/decision", json={"decision": "validated", "reviewer": "x"})
    assert bad_db.status_code == 400
    no_reviewer = client.post(f"/api/messages/BH/{AGENT_MSG}/decision", json={"decision": "validated", "reviewer": " "})
    assert no_reviewer.status_code == 400
    bad_decision = client.post(f"/api/messages/BH/{AGENT_MSG}/decision", json={"decision": "sent", "reviewer": "x"})
    assert bad_decision.status_code == 400


def test_unknown_routes_and_unavailable_services(client, monkeypatch):
    monkeypatch.setattr(console, "POLICY_URL", "http://127.0.0.1:9")  # nothing listens there
    assert client.post("/api/policy/act", json={"client_id": "x"}).status_code == 502
    assert client.get("/api/opportunities/drop_database").status_code == 404
    assert client.post("/api/jobs/rm").status_code == 404
    assert client.get("/api/jobs/agent").json()["state"] == "idle"
