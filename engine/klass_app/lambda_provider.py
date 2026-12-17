"""A batch run's provider for a Lambda endpoint: the endpoint's vLLM through the tunnel of the serving that was ready
when the run began.

A run never mixes the answers of two servers (design §15.1): once the endpoint's serving or its tunnel is no longer the
one the provider was built with, every request raises EndpointUnavailable, so the batch runner neither stores the run nor
counts an attempt, and runs it again from the start later. A request that failed the way a dead server fails (bench's
RESEND) while the serving still looks the same makes the manager check its /health at once, and the error goes back to
paced(), which sends it again.

The manager is only read here (current(), suspect()), with no lock of the runner's or the app store's held: the batch
runner calls a provider from a run's own thread.
"""
from __future__ import annotations

from bench.batch import RESEND, EndpointUnavailable
from bench.harness import ProviderError

from . import endpoints

_COPIED = ("vendor", "model", "endpoint", "endpoint_model", "not_sent")  # what paced() and describe_slot() read


class LambdaProvider:
    """provider(request) for the endpoint's current serving; EndpointUnavailable("not_ready") when it has none ready."""

    def __init__(self, manager, endpoint: dict, key, *, timeout):
        self._manager = manager
        self.endpoint_id = endpoint["id"]
        current = manager.current(self.endpoint_id)
        if current is None:
            raise EndpointUnavailable("not_ready")
        self.current = current  # (serving_id, tunnel URL): the server this provider's answers come from
        self.serving_id = current[0]
        self._provider = endpoints.provider_for(dict(endpoint, base_url=current[1]), key, None, timeout=timeout)
        for name in _COPIED:
            if hasattr(self._provider, name):
                setattr(self, name, getattr(self._provider, name))

    def __call__(self, request):
        if self._manager.current(self.endpoint_id) != self.current:
            raise EndpointUnavailable("changed")
        try:
            return self._provider(request)
        except EndpointUnavailable:
            raise
        except ProviderError as e:
            if self._manager.current(self.endpoint_id) != self.current:
                raise EndpointUnavailable(str(e))  # the tunnel or the instance went away under this request
            if RESEND.search(str(e)):
                self._manager.suspect(self.endpoint_id)
            raise
