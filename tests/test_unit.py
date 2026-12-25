from tomato import agent, cache, guardrails


def test_redacts_all_pii():
    text = "mail a.b@x.co.in, call +91 98765 43210 or 9876543210, aadhaar 2345 6789 0123, pan ABCDE1234F, ९८७६५४३२१०"
    out = guardrails.redact(text)
    for secret in ("a.b@x", "98765", "2345", "ABCDE1234F", "९८७६"):
        assert secret not in out
    assert guardrails.redact("order ORD-1001 cost 320") == "order ORD-1001 cost 320"


def test_blocked_topic():
    msgs = [{"role": "user", "content": "Tell me about Elections"}]
    assert guardrails.blocked_topic(msgs, ["election"]) == "election"
    assert guardrails.blocked_topic(msgs, ["elect"]) is None


def test_schema():
    schema = {"type": "object", "required": ["a"]}
    assert guardrails.check_json('```json\n{"a":1}\n```', schema)[1] is None
    assert guardrails.check_json('{"b":1}', schema)[1]


def test_cache_guards():
    assert cache.fingerprint("refund order 1001") != cache.fingerprint("refund order 1002")
    assert cache.fingerprint("can I cancel") != cache.fingerprint("can I not cancel")


def test_refund_policy():
    agent.REFUNDS.clear()
    assert agent.run_tool("issue_refund", {"order_id": "ORD-1001"}) == {"refunded_inr": 320}
    assert "refused" in agent.run_tool("issue_refund", {"order_id": "ORD-1001"})
    assert "refused" in agent.run_tool("issue_refund", {"order_id": "ORD-1003"})
    assert "refused" in agent.run_tool("issue_refund", {"order_id": "ORD-1004"})
