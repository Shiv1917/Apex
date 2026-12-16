import asyncio
import re

import pytest
from fastapi.testclient import TestClient

from apex.api.app import create_app
from apex.config import ConfigError
from apex.mcp_servers.common import close_databases
from apex.runtime import open_orchestrator

KEY = {"X-APEX-Key": "test-key"}


@pytest.fixture
def client(env):
    async def fill():
        async with open_orchestrator(workers=4, in_process_tools=True) as o:
            await o.run(workers=4)

    asyncio.run(fill())
    with TestClient(create_app(in_process_tools=True)) as c:
        yield c
    close_databases()


def pending(client, code, readable=True):
    rows = client.get("/reviews?status=PENDING", headers=KEY).json()
    return next(r for r in rows if r["request"]["reason_codes"] == [code])


def test_key_is_required_everywhere(client):
    assert client.get("/health").json() == {"status": "ok"}
    for path in ("/invoices", "/invoices/x", "/reviews", "/metrics"):
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"X-APEX-Key": "wrong"}).status_code == 401
    assert client.post("/reviews/x", json={}).status_code == 401
    for path in ("/ui/reviews", "/ui/reviews/x", "/ui/documents/x/0"):
        assert client.get(path, follow_redirects=False).headers["location"] == "/ui/login"


def test_api_does_not_start_without_a_key(env, monkeypatch):
    monkeypatch.delenv("APEX_API_KEY")
    with pytest.raises(ConfigError):
        create_app()


def test_lists_details_and_metrics(client):
    runs = client.get("/invoices", headers=KEY).json()
    assert len(runs) == 50 and isinstance(runs[0]["cost_usd"], str)
    posted = client.get("/invoices?state=POSTED&outcome=AUTO_POST", headers=KEY).json()
    assert 0 < len(posted) < 50 and {r["state"] for r in posted} == {"POSTED"}
    detail = client.get(f"/invoices/{posted[0]['invoice_id']}", headers=KEY).json()
    assert detail["erp"]["status"] == "POSTED" and detail["audit_trail"] and detail["timeline"]
    bank = detail["extraction"]["bank_account"]
    assert all(v is None or v.startswith("****") for v in bank.values())
    m = client.get("/metrics", headers=KEY).json()
    assert m["invoices_decided"] == 50 and m["pending_reviews"] > 0
    assert m["straight_through_rate"] == round(len(posted) / 50, 4)
    assert client.get("/invoices/nope", headers=KEY).status_code == 404


def test_approve_through_the_api(client):
    review = pending(client, "PRICE_VARIANCE_OVER_TOLERANCE")
    url = f"/reviews/{review['review_id']}"
    assert (
        client.post(url, headers=KEY, json={"reviewer": " ", "action": "REJECT"}).status_code == 422
    )
    assert client.post(url, headers=KEY, json={"action": "REJECT"}).status_code == 422
    answer = client.post(url, headers=KEY, json={"reviewer": "Sam", "action": "APPROVE_POST"})
    assert answer.status_code == 200 and answer.json()["reviewer"] == "Sam"
    detail = client.get(f"/invoices/{review['invoice_id']}", headers=KEY).json()
    assert detail["run"]["state"] == "POSTED"
    assert "reviewer:Sam" in [a["actor"] for a in detail["audit_trail"]]
    again = client.post(url, headers=KEY, json={"reviewer": "Sam", "action": "REJECT"})
    assert again.status_code == 409


def test_security_flag_needs_a_comment_to_approve(client):
    url = f"/reviews/{pending(client, 'BANK_DETAILS_MISMATCH')['review_id']}"
    body = {"reviewer": "Sam", "action": "APPROVE_POST"}
    assert client.post(url, headers=KEY, json=body).status_code == 422
    body["comment"] = "Called the supplier, new account confirmed"
    assert client.post(url, headers=KEY, json=body).status_code == 200


def test_approving_an_unreadable_invoice_leaves_it_on_hold(client):
    rows = client.get("/reviews?status=PENDING", headers=KEY).json()
    review = next(r for r in rows if "total" not in r["request"]["evidence"])
    body = {"reviewer": "Sam", "action": "APPROVE_POST"}
    client.post(f"/reviews/{review['review_id']}", headers=KEY, json=body)
    run = client.get(f"/invoices/{review['invoice_id']}", headers=KEY).json()["run"]
    assert run["state"] == "ON_HOLD" and "NOT_POSTABLE" in run["errors"][-1]


def test_whole_review_in_the_browser_pages(client):
    assert client.post("/ui/login", data={"key": "nope"}).status_code == 401
    queue = client.post("/ui/login", data={"key": "test-key"})
    assert "Invoices waiting for review" in queue.text
    assert "test-key" not in str(client.cookies)
    review = pending(client, "QTY_EXCEEDS_RECEIVED")
    url = f"/ui/reviews/{review['review_id']}"
    assert url in queue.text
    page = client.get(url)
    assert review["request"]["summary"].split()[1] in page.text
    for word in ("Approve and post", "Reject", "Request info", "Received", "Original document"):
        assert word in page.text
    for document in set(re.findall(r'(?:src|href)="(/ui/documents/[^"]+)"', page.text)):
        file = client.get(document)
        assert file.status_code == 200 and file.headers["content-disposition"].startswith("inline")
    assert client.get(f"/ui/documents/{review['invoice_id']}/99").status_code == 404

    page = client.post(
        url, data={"reviewer": "Sam", "action": "REQUEST_INFO", "comment": "<b>x</b>"}
    )
    assert "REQUEST_INFO" in page.text and "Reopen for review" in page.text
    assert "<b>x</b>" not in page.text and "&lt;b&gt;x" in page.text  # escaped
    client.post(f"/ui/invoices/{review['invoice_id']}/reopen", data={"reviewer": "Sam"})
    second = pending(client, "QTY_EXCEEDS_RECEIVED")
    rows = client.get("/reviews?status=PENDING", headers=KEY).json()
    second = next(r for r in rows if r["invoice_id"] == review["invoice_id"])
    assert second["review_id"] != review["review_id"]
    done = client.post(
        f"/ui/reviews/{second['review_id']}", data={"reviewer": "Sam", "action": "REJECT"}
    )
    assert "REJECT" in done.text
    run = client.get(f"/invoices/{review['invoice_id']}", headers=KEY).json()["run"]
    assert run["state"] == "REJECTED"


def test_active_content_is_never_served_inline(client, conn):
    run = client.get("/invoices?limit=1", headers=KEY).json()[0]
    conn.execute(
        "UPDATE workflow_runs SET message = jsonb_set(message, '{attachments}', "
        "jsonb_build_array(jsonb_build_object('filename', 'x.html', 'content_type', 'text/html', "
        "'sha256', '', 'path', %s::text))) WHERE invoice_id = %s",
        (__file__, run["invoice_id"]),
    )
    client.post("/ui/login", data={"key": "test-key"})
    r = client.get(f"/ui/documents/{run['invoice_id']}/0")
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["content-disposition"].startswith("attachment")
