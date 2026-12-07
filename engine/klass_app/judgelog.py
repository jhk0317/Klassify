"""The judge's give-ups kept in the app store, and the result each judge call belongs to (for the attempt log)."""
import threading

from bench import judge

_local = threading.local()


def current_result():
    """The result id the calling thread's judge worker is on, or None outside a worker."""
    return getattr(_local, "rid", None)


class StoredFailures(dict):
    """result_id -> failed passes, written through to the app store. Reads stay in memory."""

    def __init__(self, app):
        super().__init__(app.judge_failure_counts())
        self.app = app

    def __setitem__(self, rid, count):
        super().__setitem__(rid, count)
        self.app.set_judge_failure(rid, count)

    def pop(self, rid, *default):
        had = rid in self
        out = super().pop(rid, *default)
        if had:
            self.app.set_judge_failure(rid, None)
        return out

    def clear(self):
        super().clear()
        self.app.clear_judge_failures()


class AppJudgeWorker(judge.JudgeWorker):
    def __init__(self, store, decide, app):
        super().__init__(store, decide)
        self.failures = StoredFailures(app)

    def _one(self, rid):
        _local.rid = rid
        try:
            super()._one(rid)
        finally:
            _local.rid = None
