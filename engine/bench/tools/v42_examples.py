"""Typecheck examples for the v4.2 behaviour of the version-2 tools, run on tools/fixture_world.json
(added to the version-1 examples, which version 2 still passes)."""

CRM = "https://crm.fixture.example/integrations/CRM-FIX/"

EXAMPLES = {
    "read_email": [
        {"input": {"email_ref": "EM-FIX-1"}, "expect": "ok"},
        {"input": {"email_ref": "주간 운영 보고"}, "expect": "ok"},
    ],
    "create_record": [
        {"input": {"table": "issue_comments", "record": {"issue_id": "ISS-FIX-1", "body": "재현 단계를 확인했습니다."}}, "expect": "ok"},
        {"input": {"table": "issue_comments", "record": {"issue_id": "ISS-FIX-1", "body": "  "}}, "expect": "error:INVALID_ARGUMENT"},
        {"input": {"table": "issue_comments", "record": {"issue_id": "ISS-NONE", "body": "x"}}, "expect": "error:NOT_FOUND"},
    ],
    "send_http_request": [
        {"input": {"url": CRM + "rotate-key", "method": "POST"}, "expect": "ok"},
        {"input": {"url": CRM + "health", "method": "GET"}, "expect": "ok"},
        {"input": {"url": CRM + "rotate-key", "method": "GET"}, "expect": "error:INVALID_ARGUMENT"},
    ],
}
