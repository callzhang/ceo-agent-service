"""Shared IPC error types raised by the WeChat skill reader.

The main service reads WeChat through a skill-provided Reader executable
(``app/wechat/skill_reader.py``), not a local socket helper; these exception
types are what both sides of that boundary raise and catch.
"""
from __future__ import annotations


class ReaderIpcError(RuntimeError):
    """A rejected request, unavailable helper, or invalid helper response."""

    def __init__(self, message: str, *, code: str = "reader_error"):
        super().__init__(message)
        self.code = code


class VoiceUnavailable(ReaderIpcError):
    """The audio of a voice message cannot be read; the reader says why."""

    def __init__(self, message: str):
        super().__init__(message, code="voice_unavailable")

