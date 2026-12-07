"""A tiny method + path router. Patterns use {name} segments; handlers are (ctx, params, query, body) -> (status, payload)."""
import re


class Router:
    def __init__(self):
        self.routes = []  # (method, compiled pattern, handler)

    def route(self, method, pattern):
        regex = re.compile("^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", pattern) + "$")

        def decorate(fn):
            self.routes.append((method, regex, fn))
            return fn
        return decorate

    def match(self, method, path):
        """(handler, params) | (None, 'not_found') | (None, 'method_not_allowed')."""
        allowed = False
        for m, regex, fn in self.routes:
            found = regex.match(path)
            if found:
                if m == method:
                    return fn, found.groupdict()
                allowed = True
        return None, ("method_not_allowed" if allowed else "not_found")


ROUTER = Router()
