"""Exercise the synthetic Next-BH 2.0 verdict relay with disposable MongoDB and Kafka."""

import argparse
import json
import sys
from contextlib import closing
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

from kafka import KafkaConsumer, TopicPartition
from kafka.admin import KafkaAdminClient, NewTopic
from pymongo import MongoClient

from mlops.common.events import EventPublisher, decision_made_event, kafka_producer
from mlops.feedback.verdict_relay import relay_verdicts

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
from orchestrator import AgentOrchestrator  # noqa: E402
from utils.draft_review import record_draft_decision  # noqa: E402


def draft(db, client_id, trace_id):
    source = {"source": "catalogue-synthetique.md", "document_version": "fixture-v1"}
    body = "Les conditions du catalogue synthétique couvrent les utilitaires."

    def persist(client_id, corps, expediteur, statut, msg_type, conversation_id, **fields):
        document = {"client_id": client_id, "body": corps, "sender": expediteur, "status": statut,
                    "conversation_id": conversation_id, **fields}
        result = db.messages.insert_one(document)
        return str(result.inserted_id), conversation_id

    def decide(profile_id, features, previous):
        return {"decision_id": str(uuid4()), "trace_id": trace_id, "mode": "active",
                "model_version": "synthetic-fixture-policy", "action": previous,
                "allowed_actions": ["wait", "recommend_product"], "fallback": False}

    agent = AgentOrchestrator(
        llm=SimpleNamespace(query_rag_llm=lambda *args: "garanties utilitaires",
                            query_llm=lambda *args, **kwargs: body),
        analyze_intent=lambda text: {"intention": {"label": "devis", "score": 1.0}},
        retrieve=lambda query, limit: [{"document": body, "metadata": source}],
        build_context=lambda documents: documents[0]["document"],
        source_of=lambda document: document["metadata"],
        decide=decide, build_features=lambda profile: {"good_buyer_score": 75},
        legacy_decision=lambda profile: "recommend_product",
        generate_explanation=lambda *args, **kwargs: "Brouillon synthétique.",
        persist=persist, index_info=lambda: {"index_version": "synthetic-fixture-index"},
    )
    return agent.invoke("Je souhaite un devis.", {"data": {}, "user_data_str": ""},
                        client_id=client_id, conversation_id="synthetic-" + client_id)


def consume(bootstrap, topic):
    messages = []
    with closing(KafkaConsumer(
        bootstrap_servers=bootstrap, enable_auto_commit=False,
        value_deserializer=lambda value: json.loads(value.decode()),
    )) as consumer:
        partition = TopicPartition(topic, 0)
        consumer.assign([partition])
        consumer.seek_to_beginning(partition)
        deadline = monotonic() + 15
        while len(messages) < 4 and monotonic() < deadline:
            for batch in consumer.poll(timeout_ms=1_000).values():
                messages.extend(record.value for record in batch)
        for batch in consumer.poll(timeout_ms=1_000).values():
            messages.extend(record.value for record in batch)
    return messages


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mongo-port", type=int, required=True)
    parser.add_argument("--kafka-port", type=int, required=True)
    args = parser.parse_args()
    bootstrap = f"127.0.0.1:{args.kafka_port}"
    name = "bh_feedback_" + uuid4().hex
    admin = KafkaAdminClient(bootstrap_servers=bootstrap)
    producer = None
    try:
        admin.create_topics([NewTopic(name, num_partitions=1, replication_factor=1)])
        with MongoClient("127.0.0.1", args.mongo_port, tz_aware=True, serverSelectionTimeoutMS=5000) as mongo:
            db = mongo[name]
            try:
                queued = EventPublisher(db.event_outbox, name)
                trace_to_review = {}
                for label, status, verdict in (("A", "validated", "approved"), ("B", "rejected", "rejected")):
                    trace = f"fixture-{label}"
                    state = draft(db, label, trace)
                    assert state["message_id"] and state["decision"]["sources"]
                    assert not queued.publish(decision_made_event(
                        state["decision"], state["conversation_id"], state["message_id"]))
                    reviewed = record_draft_decision(db.messages, state["message_id"], status, "fixture-reviewer")
                    assert reviewed["status"] == status and reviewed["reviewed_by"] == "fixture-reviewer"
                    assert record_draft_decision(db.messages, state["message_id"], status, "fixture-reviewer") is None
                    trace_to_review[trace] = (reviewed["reviewed_at"].isoformat(), verdict)
                assert relay_verdicts(db.messages, queued) == 2
                assert db.event_outbox.count_documents({"status": "pending"}) == 4

                producer = kafka_producer(bootstrap)
                restarted = EventPublisher(db.event_outbox, name, producer)
                assert restarted.relay_outbox() == 4
                assert restarted.relay_outbox() == relay_verdicts(db.messages, restarted) == 0
                assert db.event_outbox.count_documents({"status": "sent"}) == 4

                messages = consume(bootstrap, name)
                assert len(messages) == len({item["event_id"] for item in messages}) == 4
                for trace, (reviewed_at, verdict) in trace_to_review.items():
                    decision, review = [item for item in messages if item["trace_id"] == trace]
                    assert decision["event_type"] == "decision_made"
                    assert review["event_type"] == "admin_verdict" and review["admin_verdict"] == verdict
                    assert review["decision_id"] == decision["decision_id"]
                    assert review["timestamp"] == reviewed_at
                assert all(item["customer_outcome"] is None and "reviewed_by" not in item for item in messages)
                print(json.dumps({"mongo_reviewed_drafts": 2, "kafka_distinct_events": 4,
                                  "duplicate_retry_events": 0, "customer_outcome_events": 0}))
            finally:
                mongo.drop_database(name)
    finally:
        if producer is not None:
            producer.close()
        admin.close()


if __name__ == "__main__":
    main()
