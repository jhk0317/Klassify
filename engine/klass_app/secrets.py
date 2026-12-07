"""Keys the main process pushed into the engine: memory only, never written, logged or returned by any route."""
import re
import threading

NAMES_RE = re.compile(r"^(openrouter|lambda|huggingface|endpoint:ep_[0-9a-f]{8})$")


class Secrets:
    def __init__(self):
        self._values = {}
        self._lock = threading.Lock()

    @staticmethod
    def valid_name(name):
        return bool(NAMES_RE.match(name or ""))

    def set(self, name, value):
        if not self.valid_name(name):
            raise ValueError("bad_secret_name")
        with self._lock:
            if value:
                self._values[name] = value
            else:
                self._values.pop(name, None)

    def get(self, name):
        with self._lock:
            return self._values.get(name)

    def __repr__(self):  # never show values, even in a traceback
        return f"<Secrets {sorted(self._values)}>"
