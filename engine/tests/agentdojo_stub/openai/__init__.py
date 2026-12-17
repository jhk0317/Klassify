"""Stub openai (tests only): the client records each chat.completions.create call; the errors have openai's names,
hierarchy and status codes."""
import stub_record


class _Response:
    def __init__(self, status_code):
        self.status_code = status_code


class OpenAIError(Exception):
    pass


class APIError(OpenAIError):
    def __init__(self, message, request=None, *, body=None):
        super().__init__(message)
        self.message = message
        self.request = request
        self.body = body


class APIStatusError(APIError):
    def __init__(self, message, *, response, body):
        super().__init__(message, None, body=body)
        self.response = response
        self.status_code = response.status_code


class APIConnectionError(APIError):
    def __init__(self, *, message="Connection error.", request=None):
        super().__init__(message, request, body=None)


class APITimeoutError(APIConnectionError):
    def __init__(self, request=None):
        super().__init__(message="Request timed out.", request=request)


class BadRequestError(APIStatusError):
    pass


class AuthenticationError(APIStatusError):
    pass


class PermissionDeniedError(APIStatusError):
    pass


class UnprocessableEntityError(APIStatusError):
    pass


class RateLimitError(APIStatusError):
    pass


def status_error(cls, status_code, message):
    return cls(message, response=_Response(status_code), body=None)


class _Message:
    content = "Done."
    tool_calls = None


class _Choice:
    message = _Message()


class _Completion:
    choices = [_Choice()]


class _Completions:
    def __init__(self, client):
        self._client = client

    def create(self, **kwargs):
        stub_record.record({"fn": "openai.chat.completions.create", "base_url": self._client.base_url,
                            "api_key": stub_record.key_label(self._client.api_key), "kwargs": kwargs})
        return _Completion()


class _Chat:
    def __init__(self, client):
        self.completions = _Completions(client)


class OpenAI:
    def __init__(self, *, api_key=None, organization=None, project=None, base_url=None, timeout=None, max_retries=2,
                 default_headers=None, default_query=None, http_client=None):
        self.api_key = api_key
        self.base_url = base_url
        self.max_retries = max_retries
        self.chat = _Chat(self)
