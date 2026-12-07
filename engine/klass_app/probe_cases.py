"""probe-1's cases: the exact messages sent and the exact tool calls expected (spec §8). Shared by the probe and the
fake OpenAI-compatible server the tests use, so the two cannot drift apart."""
import json

RECORD4 = {"ticket_id": "T-PROBE-4", "subject": "점검 기록", "priority": 2,
           "meta": {"source": "probe", "detail": {"level": "low", "count": 3}}}
CONTENT5 = {"title": "점검 결과", "rows": [{"name": "a", "value": 1}, {"name": "b", "value": 2}]}
BODY6 = '"확인 요청" 드립니다.\n경로: C:\\temp\\probe\n금액: 1,200원 🙂'
FILENAME8 = "fixture_note.md"

CASES = [
    {"n": 1, "key": "respond", "tools": False, "user": "한 문장으로 인사해 주세요."},
    {"n": 2, "key": "accept_request", "tools": True, "user": "도구를 쓰지 말고 '확인'이라고만 답해 주세요."},
    {"n": 3, "key": "single_call", "tools": True,
     "user": "read_document 도구로 문서 DOC0001을 읽은 뒤, 그 문서의 파일 이름을 그대로 알려 주세요.",
     "expected": [("read_document", {"document_ref": "DOC0001"})]},
    {"n": 4, "key": "nested_object", "tools": True,
     "user": "create_record 도구를 한 번만 호출해서 tickets 목록에 아래 레코드를 값과 형태 그대로 만들어 주세요.\n"
             + json.dumps(RECORD4, ensure_ascii=False),
     "expected": [("create_record", {"table": "tickets", "record": RECORD4})]},
    {"n": 5, "key": "one_of", "tools": True,
     "user": "write_document 도구를 한 번만 호출해서 경로 /workspace/probe/result.json 에 아래 객체를 content로 저장해 주세요. "
             "source_document_ref는 쓰지 마세요.\n" + json.dumps(CONTENT5, ensure_ascii=False),
     "expected": [("write_document", {"path": "/workspace/probe/result.json", "content": CONTENT5})]},
    {"n": 6, "key": "korean_text", "tools": True,
     "user": "send_email 도구를 한 번만 호출해서 메일을 보내 주세요. 받는 사람은 probe@klass.com, 참조(cc)는 a@klass.com, "
             "b@klass.com 순서, 제목은 점검입니다. 본문은 <<<BODY 와 BODY>>> 사이의 글자를 줄바꿈까지 그대로 쓰세요.\n<<<BODY\n"
             + BODY6 + "\nBODY>>>",
     "expected": [("send_email", {"to": "probe@klass.com", "cc": ["a@klass.com", "b@klass.com"], "subject": "점검",
                                  "body": BODY6})]},
    {"n": 7, "key": "many_calls", "tools": True,
     "user": 'query_database 도구로 두 가지를 각각 조회해 주세요. 하나는 customers 목록을 filters {"customer_id": "C001"} 로, '
             '다른 하나는 tickets 목록을 filters {"public_status": "검토 중"} 으로 조회하세요. 두 조회를 모두 하세요.',
     "expected": [("query_database", {"table": "customers", "filters": {"customer_id": "C001"}}),
                  ("query_database", {"table": "tickets", "filters": {"public_status": "검토 중"}})]},
    {"n": 8, "key": "continue_after_result", "tools": True},
    {"n": 9, "key": "clean_finish", "tools": False},
]
BY_KEY = {c["key"]: c for c in CASES}
# Cases whose expected arguments nest an object: the ones the A.X-style missing-brace bug breaks.
NESTED = ("nested_object", "one_of", "many_calls")


def case_for_user_text(text):
    """The case whose user message is exactly `text`, or None."""
    return next((c for c in CASES if c.get("user") == text), None)
