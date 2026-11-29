"""Synthetic contract checks for Christopher's T03 downstream credential boundary."""
import ast
import ipaddress
import json
import logging
import re
import subprocess
import sys
import secrets
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from unittest.mock import Mock

import pytest

SOURCE = Path(__file__).parents[1] / "christopher.py"
module_ast = ast.parse(SOURCE.read_text())
function = next(n for n in module_ast.body if isinstance(n, ast.FunctionDef) and n.name == "call_tool")
ns = {
    "TOOLS": frozenset({"nl_query", "scrape_article", "scrape_links", "parse_rss", "slack_send", "github_create_issue", "stripe_customer_lookup"}),
    "BI_URL": "http://127.0.0.1:8101", "API_URL": "http://127.0.0.1:8102", "CONTENT_URL": "http://127.0.0.1:8103",
    "BI_ORIGIN": "http://127.0.0.1:8101", "API_ORIGIN": "http://127.0.0.1:8102", "CONTENT_ORIGIN": "http://127.0.0.1:8103",
    "FUSIONAL_BI_KEY": "synthetic-bi", "FUSIONAL_API_READ_KEY": "synthetic-read",
    "FUSIONAL_API_WRITE_KEY": "synthetic-write", "FUSIONAL_CONTENT_KEY": "synthetic-content",
    "FUSIONAL_API_KEY": "legacy-synthetic", "FUSIONAL_LEGACY_SHARED_KEY": False,
    "logger": logging.getLogger("test"), "secrets": secrets, "json": json,
    "urlsplit": urlsplit, "ipaddress": ipaddress, "re": re,
    "requests": SimpleNamespace(post=Mock(), exceptions=SimpleNamespace(ConnectionError=ConnectionError)),
}
exec(compile(ast.Module(body=[function], type_ignores=[]), str(SOURCE), "exec"), ns)

class Response:
    def raise_for_status(self): pass
    def json(self): return {"rows": [], "sql": "select 1"}


def setup_function():
    ns["requests"].post.reset_mock(return_value=True, side_effect=True)
    ns["requests"].post.return_value = Response()


def test_approved_read_uses_service_key_and_disables_redirects():
    assert "no results" in ns["call_tool"]("nl_query", {}, caller="confirmed-http-owner")
    args, kwargs = ns["requests"].post.call_args
    assert args[0] == "http://127.0.0.1:8101/nl-query"
    assert kwargs["headers"]["X-API-Key"] == "synthetic-bi"
    assert kwargs["allow_redirects"] is False


def test_write_caller_uses_separate_write_credential():
    ns["requests"].post.return_value = Response()
    ns["call_tool"]("github_create_issue", {"repo": "fixture"}, caller="confirmed-http-owner")
    assert ns["requests"].post.call_args.kwargs["headers"]["X-API-Key"] == "synthetic-write"


def test_missing_credential_denies_without_downstream_call():
    ns["FUSIONAL_CONTENT_KEY"] = ""
    try:
        result = ns["call_tool"]("scrape_article", {"url": "https://example.test"}, caller="confirmed-http-owner")
        assert "denied" in result.lower()
        ns["requests"].post.assert_not_called()
    finally:
        ns["FUSIONAL_CONTENT_KEY"] = "synthetic-content"


def test_legacy_shared_key_requires_explicit_opt_in():
    ns["FUSIONAL_API_WRITE_KEY"] = ""
    try:
        ns["call_tool"]("github_create_issue", {}, caller="confirmed-http-owner")
        ns["requests"].post.assert_not_called()
        ns["FUSIONAL_LEGACY_SHARED_KEY"] = True
        ns["call_tool"]("github_create_issue", {}, caller="confirmed-http-owner")
        assert ns["requests"].post.call_args.kwargs["headers"]["X-API-Key"] == "legacy-synthetic"
    finally:
        ns["FUSIONAL_API_WRITE_KEY"] = "synthetic-write"
        ns["FUSIONAL_LEGACY_SHARED_KEY"] = False


def test_reconfigured_destination_requires_separate_origin_approval():
    original = ns["CONTENT_URL"]
    ns["CONTENT_URL"] = "https://attacker.example"
    try:
        assert "upstream request failed" in ns["call_tool"]("scrape_article", {"url": "https://example.test"}, caller="confirmed-http-owner").lower()
        ns["requests"].post.assert_not_called()
    finally:
        ns["CONTENT_URL"] = original


@pytest.mark.parametrize(
    "setting,value",
    [("CONTENT_ORIGIN", "https://bad host"), ("CONTENT_URL", "http://bad host")],
)
def test_malformed_origin_configuration_fails_before_mock_http(setting, value):
    original = ns[setting]
    ns[setting] = value
    try:
        result = ns["call_tool"]("scrape_article", {"url": "https://example.test"}, caller="confirmed-http-owner")
        assert "upstream request failed" in result.lower()
        ns["requests"].post.assert_not_called()
    finally:
        ns[setting] = original


@pytest.mark.parametrize("option", ["--key", "--key="])
def test_retired_key_option_never_echoes_supplied_value(option):
    script = SOURCE.parents[0] / "rotate_keys.py"
    secret = "synthetic-secret-do-not-echo"
    command = [sys.executable, str(script), option + secret] if option.endswith("=") else [sys.executable, str(script), option, secret]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    assert result.returncode == 2
    assert secret not in result.stdout
    assert secret not in result.stderr
