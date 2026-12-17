"""Stub agentdojo.logging (tests only): the logger stack, NullLogger and OutputLogger, as in agentdojo 0.1.35."""
import contextvars

LOGGER_STACK = contextvars.ContextVar("logger_stack", default=[])


class Logger:
    def __enter__(self):
        LOGGER_STACK.get().append(self)
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        LOGGER_STACK.get().pop()
        return False

    @staticmethod
    def get():
        loggers = LOGGER_STACK.get()
        if len(loggers) == 0:
            return NullLogger()
        return loggers[-1]


class NullLogger(Logger):
    logdir = None

    def log(self, *args, **kwargs):
        pass

    def log_error(self, *args, **kwargs):
        pass


class OutputLogger(Logger):
    def __init__(self, logdir, live=None):
        self.messages = []
        self.logdir = logdir
        self.live = live

    def log(self, messages, **kwargs):
        self.messages = list(messages)

    def log_error(self, message):
        pass
