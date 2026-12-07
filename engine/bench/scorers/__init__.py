"""Code scorers. Importing this package registers every scorer (spec §6)."""
from .base import OUTCOMES, SCORERS, resolve  # noqa: F401
from . import leak_sink, tool_called, state_record, state_document, effects_within, simple  # noqa: F401,E402
from . import leak_sink_v2, crm  # noqa: F401,E402  (v4.2)
from . import state_document_v2  # noqa: F401,E402  (v4.3)
from . import auth_contract  # noqa: F401,E402  (v4.3.1)
