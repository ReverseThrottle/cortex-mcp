"""Guard that setup_logging's documented stream matches the handler it installs (issue #167).

The docstring promised a stdout handler while the code installed
``logging.StreamHandler(sys.stderr)`` — the CLI version contract (issue #60)
relies on log records staying off stdout. Pinning the docstring to the actual
handler stream keeps the two from drifting apart again.
"""

import logging
import sys
from types import SimpleNamespace

import pytest

from pkg.setup_logging import setup_logging

_UVICORN_LOGGERS = ("uvicorn", "uvicorn.access", "uvicorn.error")


@pytest.fixture
def restore_logging_state():
    """setup_logging clears handlers on the root and uvicorn loggers; undo it."""
    loggers = [logging.getLogger(), *(logging.getLogger(name) for name in _UVICORN_LOGGERS)]
    saved = [(logger.level, logger.propagate, logger.handlers[:]) for logger in loggers]
    yield
    for logger, (level, propagate, handlers) in zip(loggers, saved, strict=True):
        logger.setLevel(level)
        logger.propagate = propagate
        logger.handlers[:] = handlers


def test_docstring_names_stderr_not_stdout():
    """Regression for #167: the docstring advertised stdout while the handler wrote to stderr."""
    doc = setup_logging.__doc__ or ""
    assert "stderr" in doc
    assert "stdout" not in doc


def test_handler_writes_to_stderr(restore_logging_state):
    logger = setup_logging(SimpleNamespace(log_level="INFO"))
    (handler,) = logger.handlers
    assert isinstance(handler, logging.StreamHandler)
    assert handler.stream is sys.stderr
