"""Operator-safe failures. Upstream exception text must never reach public metadata."""

import traceback

import requests


class PipelineError(ValueError):
    """A deliberately public, internally constructed diagnostic."""


class SourceSchemaError(RuntimeError):
    """A public header diagnostic, preserving the converters' RuntimeError API."""


def failure_detail(exc):
    if isinstance(exc, (PipelineError, SourceSchemaError)):
        return str(exc)
    if isinstance(exc, requests.RequestException):
        response = getattr(exc, "response", None)
        status = f" HTTP {response.status_code}" if response is not None else ""
        return type(exc).__name__ + status
    frames = traceback.extract_tb(exc.__traceback__)
    location = f" in {frames[-1].name} at line {frames[-1].lineno}" if frames else ""
    return type(exc).__name__ + location
