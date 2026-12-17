"""Stub anthropic (tests only): the client records each messages.create call."""
import stub_record


class AnthropicError(Exception):
    pass


class _Messages:
    def __init__(self, client):
        self._client = client

    def create(self, **kwargs):
        stub_record.record({"fn": "anthropic.messages.create", "base_url": self._client.base_url,
                            "api_key": stub_record.key_label(self._client.api_key), "model": kwargs.get("model")})
        return {"role": "assistant", "content": "Done."}


class Anthropic:
    def __init__(self, *, api_key=None, auth_token=None, base_url=None, timeout=None, max_retries=2,
                 default_headers=None, default_query=None, http_client=None):
        self.api_key = api_key
        self.auth_token = auth_token
        self.base_url = base_url
        self.max_retries = max_retries
        self.messages = _Messages(self)
