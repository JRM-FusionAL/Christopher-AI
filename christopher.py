#!/usr/bin/env python3
"""
christopher.py - Local Voice AI Orchestrator
Connects whisper.cpp ASR + llama-server LLM + Piper TTS + FusionAL MCP tools

Modes:
  --chat   : text input/output (no mic, no TTS)
  --voice  : full voice pipeline (default)
  --server : OpenAI-compatible HTTP server for OpenClaw/Telegram integration

Usage:
  python3 christopher.py --chat
  python3 christopher.py --voice
  python3 christopher.py --server --server-port 8090
"""

import argparse
import json
import ipaddress
import secrets
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import threading
import requests
import scipy.io.wavfile as wavfile
from pathlib import Path
from urllib.parse import urlsplit
from dotenv import dotenv_values
if sys.platform != "win32":
    import fcntl

try:
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse
    from owner_access import OwnerAccess, PendingActions
    import uvicorn
    _FASTAPI_AVAILABLE = True
except ImportError:
    _FASTAPI_AVAILABLE = False

# ── Config ────────────────────────────────────────────────────────────────────

ENV = dotenv_values(Path(__file__).parent / ".env")

MODEL_PROFILES = {
    "llama32-3b": {
        "label": "Llama 3.2 3B Instruct Q4_K_M",
        "default_ngl": 99,
        "default_ctx": 2048,
        "candidates": [
            ENV.get("LLAMA_MODEL_LLAMA32_3B", ""),
            "~/llama.cpp/models/Llama-3.2-3B-Instruct-Q4_K_M.gguf",
            "/home/oledad/llama.cpp/models/Llama-3.2-3B-Instruct-Q4_K_M.gguf",
            "/data/models/Llama-3.2-3B-Instruct-Q4_K_M.gguf",
        ],
    },
    "qwen25-3b": {
        "label": "Qwen2.5 3B Instruct Q4_K_M",
        "default_ngl": 99,
        "default_ctx": 2048,
        "candidates": [
            ENV.get("LLAMA_MODEL_QWEN25_3B", ""),
            "~/llama.cpp/models/Qwen2.5-3B-Instruct-Q4_K_M.gguf",
            "/home/oledad/llama.cpp/models/Qwen2.5-3B-Instruct-Q4_K_M.gguf",
            "/data/models/Qwen2.5-3B-Instruct-Q4_K_M.gguf",
        ],
    },
    "mistral-7b": {
        "label": "Mistral 7B Instruct v0.2 Q4_K_M",
        "default_ngl": 28,
        "default_ctx": 512,
        "candidates": [
            ENV.get("LLAMA_MODEL_MISTRAL_7B", ""),
            "~/llama.cpp/models/mistral-7b-instruct-v0.2.Q4_K_M.gguf",
            "/home/oledad/llama.cpp/models/mistral-7b-instruct-v0.2.Q4_K_M.gguf",
            "/data/models/mistral-7b-instruct-v0.2.Q4_K_M.gguf",
        ],
    },
    "gemma4": {
        "label": "Gemma 4 E4B Instruct Q4_K_M",
        "default_ngl": 99,
        "default_ctx": 2048,
        "candidates": [
            ENV.get("LLAMA_MODEL_GEMMA4", ""),
            "~/llama.cpp/models/gemma-4-E4B-it-Q4_K_M.gguf",
            "/home/oledad/llama.cpp/models/gemma-4-E4B-it-Q4_K_M.gguf",
            "/data/models/gemma-4-E4B-it-Q4_K_M.gguf",
        ],
    },
}

DEFAULT_MODEL_PROFILE = ENV.get("MODEL_PROFILE", "llama32-3b")


def _expand(path: str) -> str:
    return os.path.expanduser(os.path.expandvars(path))


def _first_existing_path(candidates: list[str]) -> str:
    first_non_empty = ""
    for raw in candidates:
        if not raw:
            continue
        candidate = _expand(raw)
        if not first_non_empty:
            first_non_empty = candidate
        if Path(candidate).exists():
            return candidate
    return first_non_empty


def _which_any(candidates: list[str], fallback: str = "") -> str:
    for name in candidates:
        found = shutil.which(name)
        if found:
            return found
    return fallback


def _resolve_model_path(profile: str, explicit_path: str = "") -> str:
    profile_data = MODEL_PROFILES.get(profile, MODEL_PROFILES[DEFAULT_MODEL_PROFILE])
    return _first_existing_path([explicit_path, *profile_data["candidates"]])


def _profile_default(profile: str, key: str) -> int:
    profile_data = MODEL_PROFILES.get(profile, MODEL_PROFILES[DEFAULT_MODEL_PROFILE])
    return int(profile_data[key])

LLAMA_SERVER_BIN  = _first_existing_path([
    ENV.get("LLAMA_SERVER_BIN", ""),
    "~/llama.cpp/build/bin/llama-server",
    "~/llama.cpp/build/bin/llama-server.exe",
    "/home/oledad/llama.cpp/build/bin/llama-server",
])
CURRENT_MODEL_PROFILE = DEFAULT_MODEL_PROFILE
LLAMA_MODEL       = _resolve_model_path(CURRENT_MODEL_PROFILE, ENV.get("LLAMA_MODEL", ""))
LLAMA_SERVER_URL  = ENV.get("LLAMA_SERVER_URL", "http://localhost:8080")
# Ollama requires an explicit "model" in /v1/chat/completions; llama-server does not
# (it serves whichever single model it was launched with). Left empty, behaviour is
# byte-identical to before, so a llama-server backend still works unchanged.
LLM_MODEL_NAME    = ENV.get("LLM_MODEL_NAME", "")
LLAMA_NGL         = int(ENV.get("LLAMA_NGL", str(_profile_default(CURRENT_MODEL_PROFILE, "default_ngl"))))
LLAMA_THREADS     = int(ENV.get("LLAMA_THREADS", "4"))
LLAMA_CTX         = int(ENV.get("LLAMA_CTX", str(_profile_default(CURRENT_MODEL_PROFILE, "default_ctx"))))

WHISPER_BIN       = _first_existing_path([
    ENV.get("WHISPER_BIN", ""),
    "~/whisper.cpp/build/bin/whisper-cli",
    "~/whisper.cpp/build/bin/whisper-cli.exe",
    "/home/oledad/whisper.cpp/build/bin/whisper-cli",
])
WHISPER_MODEL     = _first_existing_path([
    ENV.get("WHISPER_MODEL", ""),
    "~/whisper.cpp/models/ggml-base.en.bin",
    "/home/oledad/whisper.cpp/models/ggml-base.en.bin",
])
# Default CPU-only: llama-server occupies ~3.5GB of the 4GB card, so whisper's
# CUDA init aborts (ggml_abort in buffer alloc). Set WHISPER_NO_GPU=0 to re-enable GPU.
WHISPER_NO_GPU    = ENV.get("WHISPER_NO_GPU", "1") == "1"

PIPER_BIN         = _which_any([ENV.get("PIPER_BIN", ""), "piper", "piper.exe"], fallback="piper")
PIPER_MODEL       = _first_existing_path([
    ENV.get("PIPER_MODEL", ""),
    "~/piper_models/en_US-libritts-high.onnx",
    "/home/oledad/piper_models/en_US-libritts-high.onnx",
])
PIPER_CONFIG      = _first_existing_path([
    ENV.get("PIPER_CONFIG", ""),
    "~/piper_models/en_US-libritts-high.onnx.json",
    "/home/oledad/piper_models/en_US-libritts-high.onnx.json",
])

FUSIONAL_API_KEY  = ENV.get("FUSIONAL_API_KEY", "")  # legacy shared key, opt-in only
FUSIONAL_BI_KEY = ENV.get("FUSIONAL_BI_READ_KEY", ENV.get("FUSIONAL_BI_KEY", ""))
FUSIONAL_API_READ_KEY = ENV.get("FUSIONAL_API_READ_KEY", "")
FUSIONAL_API_WRITE_KEY = ENV.get("FUSIONAL_API_WRITE_KEY", "")
FUSIONAL_CONTENT_KEY = ENV.get("FUSIONAL_CONTENT_READ_KEY", ENV.get("FUSIONAL_CONTENT_KEY", ""))
FUSIONAL_LEGACY_SHARED_KEY = ENV.get("FUSIONAL_LEGACY_SHARED_KEY", "0") == "1"
BI_URL            = ENV.get("FUSIONAL_BI_URL", "http://localhost:8101")
API_URL           = ENV.get("FUSIONAL_API_URL", "http://localhost:8102")
CONTENT_URL       = ENV.get("FUSIONAL_CONTENT_URL", "http://localhost:8103")
BI_ORIGIN = ENV.get("FUSIONAL_BI_ORIGIN", "http://localhost:8101")
API_ORIGIN = ENV.get("FUSIONAL_API_ORIGIN", "http://localhost:8102")
CONTENT_ORIGIN = ENV.get("FUSIONAL_CONTENT_ORIGIN", "http://localhost:8103")
KNOWLEDGE_BASE_ROOT = ENV.get("KNOWLEDGE_BASE_ROOT", "C:/Users/puddi/Projects/fusional-knowledge-base")
KB_MAX_TOTAL_CHARS = int(ENV.get("KB_MAX_TOTAL_CHARS", "2800"))
KB_MAX_FILE_CHARS = int(ENV.get("KB_MAX_FILE_CHARS", "1400"))

LISTEN_SECONDS    = int(ENV.get("LISTEN_SECONDS", "5"))
# Silence gate: skip transcription when captured audio RMS falls below this
# (int16 scale). Prevents whisper hallucinating words from a quiet room.
VOICE_RMS_THRESHOLD = int(ENV.get("VOICE_RMS_THRESHOLD", "300"))
# Whisper's stock hallucinations on silence/noise — never treat these as speech.
WHISPER_HALLUCINATIONS = {
    "you", "q", "thank you", "thanks for watching", "thank you for watching",
    "bye", "so", "the", "[blank_audio]", "(silence)", "[silence]", "*silence*",
}
# VAD mode (--vad): stop recording after this much trailing silence, and never
# record a single utterance longer than VAD_MAX_SECONDS.
VAD_TRAIL_SILENCE = float(ENV.get("VAD_TRAIL_SILENCE", "1.0"))
VAD_MAX_SECONDS   = float(ENV.get("VAD_MAX_SECONDS", "15"))

# PulseAudio — uses PULSE_SERVER env var if set (e.g. for SSH audio forwarding),
# otherwise falls back to the local PulseAudio daemon socket.
PULSE_SERVER = os.environ.get("PULSE_SERVER", ENV.get("PULSE_SERVER", ""))
PULSE_ENV    = {**os.environ, **({"PULSE_SERVER": PULSE_SERVER} if PULSE_SERVER else {})}
# PAREC_DEVICE — explicit PulseAudio source name for recording.
# Prevents parec from defaulting to the monitor (loopback) source instead of the mic.
PAREC_DEVICE = os.environ.get("PAREC_DEVICE", ENV.get("PAREC_DEVICE", ""))

# ── Logging ───────────────────────────────────────────────────────────────────

_LOG_FILE = Path(__file__).parent / "christopher.log"
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(_LOG_FILE, encoding="utf-8"),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)


# ── System Prompt ─────────────────────────────────────────────────────────────

SYSTEM_PROMPT = """You are Christopher, a local AI assistant. Be brief and direct.

RULES:
- Maximum 2 sentences per response unless more is truly needed
- Never explain your capabilities unless asked
- No bullet points, no markdown, no lists
- For most questions answer directly from your own knowledge — do NOT use a tool.

TOOLS — only invoke a tool when the user explicitly asks for live external data
(business metrics, a specific URL, a Slack message, a GitHub issue, or a Stripe lookup).
Never call a tool for general knowledge, definitions, explanations, or conversation.

When a tool IS needed, output exactly one TOOL_CALL line, then stop:
TOOL_CALL: {"tool": "tool_name", "params": {"key": "value"}}

Available tools:
nl_query            - live SQL query for business data/metrics/revenue only
scrape_article      - extract text from a URL
scrape_links        - list all links on a page
parse_rss           - fetch RSS headlines. params: url, limit(optional)
slack_send          - send a Slack message. params: channel, text
github_create_issue - create a GitHub issue. params: owner, repo, title, body(optional)
stripe_customer_lookup - look up a Stripe customer. params: customer_id

After a tool runs you will receive: Tool result: <data>
Summarize the result naturally in 1-2 sentences. Do not show raw data."""


def load_knowledge_context(kb_root_override: str = "") -> tuple[str, list[str]]:
    """Load and compact FusionAL status/priorities within char limits.

    Returns: (context_text, loaded_files_list)
    """
    _kb_cache = {}
    _kb_cache_time = getattr(load_knowledge_context, '_cache_time', 0)

    if time.time() - _kb_cache_time > 300:  # 5 min cache
        kb_root_raw = kb_root_override or str(KNOWLEDGE_BASE_ROOT or "")

        if not kb_root_raw:
            logger.warning("Knowledge base root not configured")
            return "", []

        kb_root = Path(_expand(kb_root_raw))
        files = [
            kb_root / "00-CURRENT-STATUS" / "STATUS.md",
            kb_root / "00-CURRENT-STATUS" / "PRIORITIES.md",
        ]

        loaded_files = []
        sections = []
        current_total = 0

        for file_path in files:
            if not file_path.exists():
                logger.debug(f"KB file not found: {file_path}")
                continue

            try:
                # Acquire file lock for reading (Unix-like systems only; Windows uses OS-level locking)
                with open(file_path, 'r', encoding="utf-8") as fh:
                    try:
                        if sys.platform != "win32":  # Unix-like systems
                            fcntl.flock(fh.fileno(), fcntl.LOCK_SH)  # Shared lock
                        status_content = fh.read().strip()
                        if sys.platform != "win32":
                            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    except (IOError, OSError) as lock_e:
                        logger.warning(f"Could not lock KB file {file_path}: {lock_e}")
                        status_content = fh.read().strip()

                if not status_content:
                    continue

                section = f"# {file_path.name}\n{status_content}"
                projected_total = current_total + len(section) + 2

                if projected_total > KB_MAX_TOTAL_CHARS:
                    remaining = max(0, KB_MAX_TOTAL_CHARS - current_total - 2)
                    if remaining <= 0:
                        break
                    section = section[:remaining]
                    sections.append(section)
                    loaded_files.append(str(file_path))
                    logger.info(f"KB truncated at {file_path.name}")
                    break

                loaded_files.append(str(file_path))
                sections.append(section)
                current_total += len(section) + 2

            except UnicodeDecodeError as e:
                logger.warning(f"KB file {file_path} has invalid encoding: {e}")
            except Exception as e:
                logger.error(f"Failed to load KB file {file_path}: {e}")

        if sections:
            _kb_cache['context'] = "\n\n".join(sections)
            _kb_cache['files'] = loaded_files
        else:
            _kb_cache['context'] = ""
            _kb_cache['files'] = loaded_files

        load_knowledge_context._cache_time = time.time()
        load_knowledge_context._cache = _kb_cache

    cache = getattr(load_knowledge_context, '_cache', _kb_cache)
    return cache.get('context', ''), cache.get('files', [])


# ── Tool Router ───────────────────────────────────────────────────────────────

TOOLS = frozenset({
    "nl_query", "scrape_article", "scrape_links", "parse_rss",
    "slack_send", "github_create_issue", "stripe_customer_lookup",
})


def approve_local_action(tool_name: str, params: dict) -> bool:
    """Confirm this synchronous dispatch on the operator's terminal only."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return False
    code = secrets.token_hex(4)
    expires = time.monotonic() + 60
    print(f"Local operator request: {tool_name} {json.dumps(params, ensure_ascii=True)}")
    try:
        reply = input(f"Type {code} within 60 seconds to approve this action: ")
    except (EOFError, KeyboardInterrupt):
        return False
    return reply == code and time.monotonic() < expires


def call_tool(tool_name: str, params: dict, *, caller: str) -> str:
    known = isinstance(tool_name, str) and tool_name in TOOLS
    allowed = (known and isinstance(params, dict) and (caller == "confirmed-http-owner" or
               (caller == "local-operator" and approve_local_action(tool_name, params))))
    destination = "none"
    if allowed:
        destination = {
            "nl_query": "business-data", "slack_send": "slack", "github_create_issue": "github",
            "stripe_customer_lookup": "stripe",
        }.get(tool_name, "content-service")
    logger.info("action=%s caller=%s tool=%s destination=%s allowed=%s",
                secrets.token_hex(8), caller, tool_name if known else "unknown", destination, allowed)
    if not allowed:
        return "Tool request denied."

    service = {
        "nl_query": ("bi", BI_URL, BI_ORIGIN, FUSIONAL_BI_KEY),
        "scrape_article": ("content", CONTENT_URL, CONTENT_ORIGIN, FUSIONAL_CONTENT_KEY),
        "scrape_links": ("content", CONTENT_URL, CONTENT_ORIGIN, FUSIONAL_CONTENT_KEY),
        "parse_rss": ("content", CONTENT_URL, CONTENT_ORIGIN, FUSIONAL_CONTENT_KEY),
        "slack_send": ("api-write", API_URL, API_ORIGIN, FUSIONAL_API_WRITE_KEY),
        "github_create_issue": ("api-write", API_URL, API_ORIGIN, FUSIONAL_API_WRITE_KEY),
        "stripe_customer_lookup": ("api-read", API_URL, API_ORIGIN, FUSIONAL_API_READ_KEY),
    }.get(tool_name)
    if service is None:
        return "Tool request denied."
    service_name, base_url, approved_origin, service_key = service
    # Credentials are sent only to the explicitly configured service origin.
    # Redirects are disabled so requests cannot forward credentials elsewhere.
    if not service_key and FUSIONAL_LEGACY_SHARED_KEY:
        service_key = FUSIONAL_API_KEY
    if not service_key:
        logger.warning("tool denied: missing downstream credential service=%s", service_name)
        return "Tool request denied: service credential is not configured."
    headers = {"X-API-Key": service_key, "Content-Type": "application/json"}

    def post(path: str, *, timeout: int):
        base = urlsplit(base_url)
        target = urlsplit(f"{base_url.rstrip('/')}/{path.lstrip('/')}")
        def origin(parts):
            if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
                return ""
            try:
                port = parts.port
            except ValueError:
                return ""
            host = parts.hostname.lower()
            if "%" in host or any(char.isspace() or ord(char) < 33 for char in host):
                return ""
            if ":" in host:
                try:
                    host = ipaddress.ip_address(host).compressed
                except ValueError:
                    return ""
            else:
                try:
                    host = host.encode("idna").decode("ascii").lower()
                except UnicodeError:
                    return ""
                label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
                if not re.fullmatch(rf"{label}(?:\.{label})*", host) or len(host) > 253:
                    return ""
            default = (parts.scheme == "http" and port == 80) or (parts.scheme == "https" and port == 443)
            authority = f"[{host}]" if ":" in host else host
            return f"{parts.scheme.lower()}://{authority}{'' if port is None or default else f':{port}'}"
        approved_parts = urlsplit(approved_origin) if approved_origin else urlsplit("")
        base_origin = origin(base)
        approved = origin(approved_parts)
        target_origin = origin(target)
        approved_is_origin_only = approved_parts.path in {"", "/"} and not approved_parts.query and not approved_parts.fragment
        if not base_origin or not approved or not target_origin or not approved_is_origin_only or base_origin != approved or target_origin != base_origin:
            raise ValueError("configured service URL is invalid")
        return requests.post(target.geturl(), json=params, headers=headers,
                             timeout=timeout, allow_redirects=False)
    try:
        if tool_name == "nl_query":
            r = post("nl-query", timeout=30)
            r.raise_for_status()
            data = r.json()
            rows = data.get("rows", [])
            sql = data.get("sql", "")
            if not rows:
                return f"Query returned no results. SQL: {sql}"
            return f"Query: {sql}\nResults ({len(rows)} rows): {json.dumps(rows[:5], indent=2)}"

        elif tool_name == "scrape_article":
            r = post("scrape/article", timeout=30)
            r.raise_for_status()
            data = r.json()
            text = data.get("text", data.get("content", str(data)))
            return text[:2000] + ("..." if len(text) > 2000 else "")

        elif tool_name == "scrape_links":
            r = post("scrape/links", timeout=30)
            r.raise_for_status()
            links = r.json().get("links", [])
            return f"Found {len(links)} links: " + ", ".join(links[:10])

        elif tool_name == "parse_rss":
            if "limit" in params:
                params["limit"] = int(params["limit"])
            r = post("rss/parse", timeout=30)
            r.raise_for_status()
            data = r.json()
            entries = data.get("entries", [])
            summary = f"Feed: {data.get('feed_title', 'Unknown')}\n"
            for e in entries[:5]:
                summary += f"- {e.get('title', 'No title')}: {e.get('link', '')}\n"
            return summary

        elif tool_name == "slack_send":
            r = post("slack/send", timeout=15)
            r.raise_for_status()
            return f"Slack message sent to {params.get('channel')}"

        elif tool_name == "github_create_issue":
            r = post("github/create-issue", timeout=15)
            r.raise_for_status()
            data = r.json()
            return f"GitHub issue created: {data.get('html_url', 'created successfully')}"

        elif tool_name == "stripe_customer_lookup":
            r = post("stripe/customer", timeout=15)
            r.raise_for_status()
            data = r.json()
            customer = data.get("customer", {})
            return f"Customer: {customer.get('email', 'unknown')} | Charges: {len(data.get('charges', []))} | Subs: {len(data.get('subscriptions', []))}"

        else:
            return f"Unknown tool: {tool_name}"

    except requests.exceptions.ConnectionError:
        logger.error(f"tool={tool_name} connection_error FusionAL server not reachable")
        return "Tool error: FusionAL server not reachable. Is uvicorn running on :8089?"
    except Exception as e:
        logger.error("tool=%s error_type=%s", tool_name, type(e).__name__)
        return "Tool error: upstream request failed."


# ── LLM Interface ─────────────────────────────────────────────────────────────

def wait_for_server(timeout=60):
    print("⏳ Waiting for llama-server...", end="", flush=True)
    start = time.time()
    while time.time() - start < timeout:
        try:
            r = requests.get(f"{LLAMA_SERVER_URL}/health", timeout=2)
            if r.status_code == 200:
                print(" ready.")
                return True
        except Exception:
            pass
        print(".", end="", flush=True)
        time.sleep(2)
    print(" TIMEOUT")
    return False


def is_server_reachable(timeout=3) -> bool:
    # llama-server exposes /health. Ollama does not, but answers GET / with 200
    # ("Ollama is running"), so fall back to the root probe before giving up.
    for path in ("/health", "/"):
        try:
            r = requests.get(f"{LLAMA_SERVER_URL}{path}", timeout=timeout)
            if r.status_code == 200:
                return True
        except Exception:
            continue
    return False


def start_llama_server():
    from urllib.parse import urlparse
    parsed = urlparse(LLAMA_SERVER_URL)
    server_host = parsed.hostname or "127.0.0.1"
    server_port = str(parsed.port or 8080)
    cmd = [
        LLAMA_SERVER_BIN,
        "-m", LLAMA_MODEL,
        "-ngl", str(LLAMA_NGL),
        "-t", str(LLAMA_THREADS),
        "-c", str(LLAMA_CTX),
        "--host", server_host,
        "--port", server_port,
        "--log-disable",
    ]
    print(f"🚀 Starting llama-server (ngl={LLAMA_NGL}, ctx={LLAMA_CTX})...")
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def configure_model_runtime(profile: str, model_path: str = "", ngl: int | None = None, ctx: int | None = None):
    global CURRENT_MODEL_PROFILE, LLAMA_MODEL, LLAMA_NGL, LLAMA_CTX

    if profile not in MODEL_PROFILES:
        raise ValueError(f"Unknown model profile: {profile}")

    CURRENT_MODEL_PROFILE = profile
    LLAMA_MODEL = _resolve_model_path(profile, model_path or ENV.get("LLAMA_MODEL", ""))
    LLAMA_NGL = int(ngl if ngl is not None else ENV.get("LLAMA_NGL", str(_profile_default(profile, "default_ngl"))))
    LLAMA_CTX = int(ctx if ctx is not None else ENV.get("LLAMA_CTX", str(_profile_default(profile, "default_ctx"))))


def run_benchmark(prompt: str, runs: int):
    latencies = []
    print(f"🧪 Benchmarking profile={CURRENT_MODEL_PROFILE} model={os.path.basename(LLAMA_MODEL)}")
    print(f"   prompt={prompt!r}")

    for index in range(1, runs + 1):
        messages = [
            {"role": "system", "content": "You are Christopher. Be brief and direct."},
            {"role": "user", "content": prompt},
        ]
        started = time.perf_counter()
        response = chat_completion(messages, max_tokens=400)
        elapsed = time.perf_counter() - started
        latencies.append(elapsed)
        print(f"Run {index}: {elapsed:.2f}s | {response[:120]}")

    average = sum(latencies) / len(latencies)
    fastest = min(latencies)
    slowest = max(latencies)
    print()
    print(f"Average: {average:.2f}s | Fastest: {fastest:.2f}s | Slowest: {slowest:.2f}s")


def validate_runtime(voice_mode: bool, skip_server_start: bool) -> list[str]:
    problems = []

    if not skip_server_start:
        if not Path(LLAMA_SERVER_BIN).exists():
            problems.append(f"LLAMA_SERVER_BIN not found: {LLAMA_SERVER_BIN}")
        if not Path(LLAMA_MODEL).exists():
            problems.append(f"LLAMA_MODEL not found: {LLAMA_MODEL}")

    if voice_mode:
        if not Path(WHISPER_BIN).exists():
            problems.append(f"WHISPER_BIN not found: {WHISPER_BIN}")
        if not Path(WHISPER_MODEL).exists():
            problems.append(f"WHISPER_MODEL not found: {WHISPER_MODEL}")
        if not Path(PIPER_MODEL).exists():
            problems.append(f"PIPER_MODEL not found: {PIPER_MODEL}")
        if not Path(PIPER_CONFIG).exists():
            problems.append(f"PIPER_CONFIG not found: {PIPER_CONFIG}")

    return problems


def chat_completion(messages: list, max_tokens: int = 300) -> str:
    payload = {
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0.7,
        "top_p": 0.9,
        "stop": ["User:", "You:", "Tool result:", "TOOL_RESULT:"],
    }
    if LLM_MODEL_NAME:
        payload["model"] = LLM_MODEL_NAME
    headers = {"Content-Type": "application/json"}
    try:
        r = requests.post(
            f"{LLAMA_SERVER_URL}/v1/chat/completions",
            json=payload,
            headers=headers,
            timeout=120,
        )
        r.raise_for_status()
        data = r.json()
        logger.debug(f"chat_completion tokens={data.get('usage', {}).get('completion_tokens', 'unknown')}")
        msg = data["choices"][0]["message"]
        content = (msg.get("content") or "").strip()
        if not content:
            content = (msg.get("reasoning_content") or "").strip()
        return content
    except requests.exceptions.Timeout:
        logger.error("LLM timeout after 120s")
        return "LLM error: Request timed out"
    except requests.exceptions.ConnectionError:
        logger.error(f"LLM connection failed to {LLAMA_SERVER_URL}")
        return f"LLM error: Cannot reach {LLAMA_SERVER_URL}"
    except Exception as e:
        logger.error(f"LLM error: {e}")
        return f"LLM error: {e}"


def parse_tool_call(text: str):
    match = re.search(r'TOOL_CALL:\s*(\{.*\})', text, re.DOTALL | re.IGNORECASE)
    if match:
        try:
            data = json.loads(match.group(1))
            return data.get("tool"), data.get("params", {})
        except json.JSONDecodeError:
            pass
    return None, None


def run_turn(messages: list, user_input: str, voice_mode: bool) -> str:
    """Execute one conversation turn: send message, handle tool calling."""
    messages.append({"role": "user", "content": user_input})
    response = chat_completion(messages)
    tool_name, tool_params = parse_tool_call(response)

    if tool_name:
        tool_result = call_tool(tool_name, tool_params, caller="local-operator")
        if tool_result == "Tool request denied.":
            return tool_result
        logger.info(f"tool_result tool={tool_name} result_len={len(tool_result)}")
        print(f"📦 Result: {tool_result[:200]}{'...' if len(tool_result) > 200 else ''}")
        messages.append({"role": "assistant", "content": response})
        messages.append({
            "role": "user",
            "content": f"Tool result: {tool_result}\n\nNow summarize this result naturally"
                       + (" in one or two spoken sentences" if voice_mode else "") + "."
        })
        final_response = chat_completion(messages, max_tokens=200)
        messages.append({"role": "assistant", "content": final_response})
        return final_response
    else:
        messages.append({"role": "assistant", "content": response})
        return response


# ── Voice I/O ─────────────────────────────────────────────────────────────────

def _record_parec(raw_file: str) -> bool:
    """Record audio via parec (PulseAudio). Returns True on success."""
    try:
        cmd = ["parec", "--format=s16le", "--rate=16000", "--channels=1"]
        if PAREC_DEVICE:
            cmd += ["--device", PAREC_DEVICE]
        cmd.append(raw_file)
        rec_proc = subprocess.Popen(
            cmd,
            env=PULSE_ENV,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(LISTEN_SECONDS)
        rec_proc.terminate()
        try:
            rec_proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            logger.warning("parec did not terminate gracefully, killing")
            rec_proc.kill()
            rec_proc.wait()
        return os.path.exists(raw_file) and os.path.getsize(raw_file) > 0
    except FileNotFoundError:
        logger.info("parec not found, will try arecord fallback")
        return False
    except Exception as e:
        logger.error(f"parec recording failed: {e}")
        return False


def _record_arecord(wav_file: str) -> bool:
    """Record audio via arecord (ALSA). Returns True on success."""
    try:
        rec_proc = subprocess.Popen(
            ["arecord", "-f", "S16_LE", "-r", "16000", "-c", "1", "-d", str(LISTEN_SECONDS), wav_file],
            stderr=subprocess.DEVNULL,
        )
        try:
            rec_proc.wait(timeout=LISTEN_SECONDS + 5)
        except subprocess.TimeoutExpired:
            logger.warning("arecord timed out, killing")
            rec_proc.kill()
            rec_proc.wait()
        return os.path.exists(wav_file) and os.path.getsize(wav_file) > 0
    except FileNotFoundError:
        logger.error("arecord not found - neither parec nor arecord is available")
        return False
    except Exception as e:
        logger.error(f"arecord recording failed: {e}")
        return False


def listen(tmpdir: str) -> str:
    """Record mic (parec/PulseAudio with arecord/ALSA fallback) and transcribe
    with whisper.cpp.  PULSE_SERVER env var must point at the PulseAudio server
    when using parec (required for WSL2).
    """
    raw_file        = os.path.join(tmpdir, "input.raw")
    audio_file      = os.path.join(tmpdir, "input.wav")
    transcript_base = os.path.join(tmpdir, "transcript")

    print(f"🔴 Listening {LISTEN_SECONDS}s...", end="", flush=True)

    # Try parec (PulseAudio) first; fall back to arecord (ALSA)
    used_arecord = False
    if _record_parec(raw_file):
        print(" done")
    else:
        logger.info("Falling back to arecord (ALSA)")
        if not _record_arecord(audio_file):
            logger.error("All audio capture methods failed")
            return ""
        print(" done (arecord)")
        used_arecord = True

    if not used_arecord and not os.path.exists(raw_file):
        logger.error("Recording produced no audio file")
        return ""

    # Convert raw PCM -> WAV for whisper.cpp (skipped when arecord wrote WAV directly)
    if not used_arecord:
        sox_ok = False
        try:
            conv = subprocess.run(
                ["sox", "-t", "raw", "-r", "16000", "-e", "signed", "-b", "16",
                 "-c", "1", raw_file, audio_file],
                capture_output=True,
                timeout=10
            )
            sox_ok = conv.returncode == 0
            if not sox_ok:
                logger.debug(f"sox failed ({conv.returncode}), trying ffmpeg")
        except FileNotFoundError:
            logger.debug("sox not installed, trying ffmpeg")
        except subprocess.TimeoutExpired:
            logger.error("Audio conversion timeout")
            return ""
        if not sox_ok:
            try:
                subprocess.run(
                    ["ffmpeg", "-y", "-f", "s16le", "-ar", "16000", "-ac", "1",
                     "-i", raw_file, audio_file],
                    capture_output=True,
                    timeout=10
                )
            except (FileNotFoundError, subprocess.TimeoutExpired) as e:
                logger.error(f"ffmpeg failed: {e}, cannot convert audio")
                return ""

        if not os.path.exists(audio_file):
            logger.error("Audio conversion produced no output file")
            return ""

    return _transcribe(audio_file, transcript_base)


def _transcribe(audio_file: str, transcript_base: str) -> str:
    """Silence-gate, run whisper.cpp on a WAV file, and filter hallucinations."""
    try:
        _, samples = wavfile.read(audio_file)
        rms = float((abs(samples.astype("float64")) ** 2).mean() ** 0.5)
        if rms < VOICE_RMS_THRESHOLD:
            logger.info(f"silence gate: rms={rms:.0f} < {VOICE_RMS_THRESHOLD}, skipping transcription")
            return ""
        logger.info(f"audio level rms={rms:.0f} (threshold {VOICE_RMS_THRESHOLD})")
    except Exception as e:
        logger.debug(f"silence gate skipped (wav read failed: {e})")

    try:
        proc = subprocess.run(
            [WHISPER_BIN, "-m", WHISPER_MODEL, "-f", audio_file,
             "--output-txt", "--output-file", transcript_base,
             "--no-timestamps", "-t", "4"]
            + (["-ng"] if WHISPER_NO_GPU else []),
            capture_output=True,
            timeout=30
        )
        if proc.returncode != 0:
            logger.warning(f"whisper.cpp exited with code {proc.returncode}")
            logger.debug(f"whisper stderr: {proc.stderr.decode('utf-8', errors='ignore')[:200]}")
    except FileNotFoundError:
        logger.error("whisper-cli binary not found")
        return ""
    except subprocess.TimeoutExpired:
        logger.error("Whisper transcription timed out")
        return ""
    except Exception as e:
        logger.error(f"Transcription failed: {e}")
        return ""

    txt_file = transcript_base + ".txt"
    if os.path.exists(txt_file):
        try:
            with open(txt_file, encoding="utf-8") as fh:
                text = fh.read().strip()
                logger.debug(f"transcribed {len(text)} chars")
                if text.lower().strip(".!?, ") in WHISPER_HALLUCINATIONS:
                    logger.info(f"dropping whisper hallucination: {text!r}")
                    return ""
                return text
        except Exception as e:
            logger.error(f"Failed to read transcript: {e}")
            return ""
    else:
        logger.warning("Whisper produced no output")
        return ""


def listen_vad(tmpdir: str) -> str:
    """Voice-activity-triggered capture: wait for speech (RMS above the gate
    threshold), record until VAD_TRAIL_SILENCE of quiet or VAD_MAX_SECONDS,
    then transcribe. Blocks until something is said."""
    import numpy as np

    audio_file      = os.path.join(tmpdir, "input.wav")
    transcript_base = os.path.join(tmpdir, "transcript")

    cmd = ["parec", "--format=s16le", "--rate=16000", "--channels=1"]
    if PAREC_DEVICE:
        cmd += ["--device", PAREC_DEVICE]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env=PULSE_ENV)
    except FileNotFoundError:
        logger.warning("parec unavailable for VAD, falling back to fixed-window listen")
        return listen(tmpdir)

    chunk_seconds = 0.25
    chunk_bytes   = int(16000 * 2 * chunk_seconds)
    quiet_to_stop = max(1, int(VAD_TRAIL_SILENCE / chunk_seconds))
    max_chunks    = max(4, int(VAD_MAX_SECONDS / chunk_seconds))

    print("🎙  Listening — speak when ready (Ctrl+C to quit)", flush=True)
    buf: list = []
    pre = b""
    started = False
    quiet = 0
    try:
        while True:
            data = proc.stdout.read(chunk_bytes)
            if not data:
                logger.warning("VAD capture stream ended unexpectedly")
                break
            rms = float(np.sqrt((np.frombuffer(data, dtype=np.int16).astype(np.float64) ** 2).mean()))
            if not started:
                if rms >= VOICE_RMS_THRESHOLD:
                    started = True
                    buf = [pre, data]  # one chunk of pre-roll so the first word survives
                    print("🔴 Recording...", end="", flush=True)
                else:
                    pre = data
            else:
                buf.append(data)
                quiet = quiet + 1 if rms < VOICE_RMS_THRESHOLD else 0
                if quiet >= quiet_to_stop or len(buf) >= max_chunks:
                    break
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()

    if not started or not buf:
        return ""
    print(" done")
    samples = np.frombuffer(b"".join(buf), dtype=np.int16)
    wavfile.write(audio_file, 16000, samples)
    return _transcribe(audio_file, transcript_base)


def _pipe_piper_to_player(text: str, piper_cmd: list, player_cmd: list,
                           player_env: dict | None = None) -> bool:
    """Run Piper TTS piped into a player process. Returns True on success.

    Text goes to piper via a temp file (-i): piper-tts >= 1.4 mangles plain
    text on stdin, synthesizing a fraction of a second of garbage.
    """
    text_file = None
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False,
                                         encoding="utf-8") as tf:
            tf.write(text)
            text_file = tf.name
        piper_proc = subprocess.Popen(
            piper_cmd + ["-i", text_file],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        play_proc = subprocess.Popen(
            player_cmd,
            stdin=piper_proc.stdout,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=player_env,
        )
        try:
            play_proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            logger.warning("Audio playback timeout, terminating")
            play_proc.terminate()
            try:
                play_proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                play_proc.kill()
        piper_proc.wait()
        if piper_proc.returncode != 0:
            stderr_out = piper_proc.stderr.read().decode("utf-8", errors="ignore")[:200] if piper_proc.stderr else ""
            logger.warning(f"Piper exited {piper_proc.returncode}: {stderr_out}")
        return True
    except FileNotFoundError as e:
        logger.debug(f"Player not found: {e.filename}")
        return False
    except BrokenPipeError:
        logger.warning("Broken pipe during audio playback")
        return False
    except Exception as e:
        logger.error(f"Audio playback error: {e}")
        return False
    finally:
        if text_file:
            try:
                os.unlink(text_file)
            except OSError:
                pass


def speak(text: str) -> None:
    """Synthesize text with Piper TTS and play audio.

    Playback priority: paplay (PulseAudio) → aplay (ALSA) → ffplay.
    """
    if not text:
        logger.warning("speak() called with empty text")
        return

    if not Path(PIPER_BIN).exists():
        logger.error(f"Piper binary not found: {PIPER_BIN}")
        return

    piper_raw_cmd = [PIPER_BIN, "-m", PIPER_MODEL, "-q", "--output-raw"]
    piper_wav_cmd = [PIPER_BIN, "-m", PIPER_MODEL, "-q"]

    # 1. paplay (PulseAudio — primary)
    if _pipe_piper_to_player(
        text,
        piper_raw_cmd,
        ["paplay", "--raw", "--format=s16le", "--rate=22050", "--channels=1"],
        player_env=PULSE_ENV,
    ):
        return

    # 2. aplay (ALSA — native Linux fallback)
    logger.info("paplay not available, trying aplay")
    if _pipe_piper_to_player(
        text,
        piper_raw_cmd,
        ["aplay", "-f", "S16_LE", "-r", "22050", "-c", "1"],
    ):
        return

    # 3. ffplay (last resort)
    logger.info("aplay not available, trying ffplay")
    if not _pipe_piper_to_player(
        text,
        piper_raw_cmd,
        ["ffplay", "-autoexit", "-nodisp", "-f", "s16le", "-ar", "22050", "-ac", "1", "-i", "pipe:0"],
    ):
        logger.error("All audio playback methods failed (paplay, aplay, ffplay)")


# ── Server Mode ───────────────────────────────────────────────────────────────

def build_server_app(access, kb_loader=None, kb_root=None) -> "FastAPI":
    from fastapi.responses import FileResponse
    app = FastAPI(title="Christopher", version="1.0", docs_url=None, redoc_url=None, openapi_url=None)
    pending = PendingActions()
    root = Path(kb_root).resolve() if kb_root else None

    @app.middleware("http")
    async def owner_only(request, call_next):
        # Unauthenticated, minimal liveness check for local and edge monitors.
        # Only the exact GET /health is exempt; everything else needs the assertion.
        if not (request.method == "GET" and request.url.path == "/health"):
            assertions = request.headers.getlist("cf-access-jwt-assertion")
            if len(assertions) != 1 or not access.allows(assertions[0]):
                return JSONResponse({"error": "Unauthorized"}, status_code=401, headers={"Cache-Control": "no-store"})
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    def document(path):
        return (root and path.is_relative_to(root) and path.suffix.lower() in {".md", ".txt"}
                and all(not part.startswith(".") for part in path.relative_to(root).parts)
                and path.resolve() == path and path.is_file())

    @app.get("/v1/knowledge")
    def knowledge_index():
        if not root:
            return []
        return sorted(str(path.relative_to(root)) for path in root.rglob("*") if document(path))

    @app.get("/v1/knowledge/{name:path}")
    def knowledge_file(name: str):
        if not root or not document(root / name):
            return JSONResponse({"error": "Document unavailable"}, status_code=404)
        return FileResponse(root / name, media_type="text/plain")

    @app.get("/health")
    async def health():
        reachable = is_server_reachable()
        return JSONResponse({"status": "ok" if reachable else "degraded", "llm": reachable})

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        body = await request.json()
        incoming = body.get("messages", []) if isinstance(body, dict) else []
        if (not isinstance(incoming, list) or not incoming or
                not all(isinstance(m, dict) for m in incoming) or
                incoming[-1].get("role") != "user" or not isinstance(incoming[-1].get("content"), str)):
            return JSONResponse({"error": "A final user message is required"}, status_code=400)
        kb_context = kb_loader()[0] if kb_loader else ""
        base_messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        if kb_context:
            base_messages.append({
                "role": "system",
                "content": (
                    "Use this project knowledge-base context as high-priority background facts. "
                    "If user asks about current priorities/status, prefer this context over stale assumptions.\n\n"
                    f"{kb_context}"
                ),
            })

        # Strip any system messages from the client — we own the system prompt
        user_turns = [m for m in incoming if m.get("role") != "system"]
        # Cap history to last 6 turns so base_messages + history stays within LLAMA_CTX
        user_turns = user_turns[-6:]
        messages = base_messages + user_turns

        last = incoming[-1]["content"].strip()
        if last.startswith("/approve "):
            action = pending.consume(last.removeprefix("/approve "))
            response_text = (call_tool(*action, caller="confirmed-http-owner") if action
                             else "Approval expired or unavailable.")
        else:
            response_text = chat_completion(messages)
            tool, params = parse_tool_call(response_text)
            if tool:
                response_text = (pending.propose(tool, params)
                                 if isinstance(tool, str) and tool in TOOLS and isinstance(params, dict)
                                 else "Tool request denied.")
        logger.info(f"server response len={len(response_text)}")

        return {
            "id": f"chatcmpl-{int(time.time())}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": LLM_MODEL_NAME or os.path.basename(LLAMA_MODEL),
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": response_text},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }

    return app


# ── Main Loop ─────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Christopher — Local Voice AI")
    parser.add_argument("--chat",      action="store_true", help="Text chat mode (no mic/TTS)")
    parser.add_argument("--voice",     action="store_true", help="Full voice mode (default)")
    parser.add_argument("--vad",       action="store_true",
                        help="Hands-free voice mode: record when speech is detected instead of push-to-talk")
    parser.add_argument("--no-server", action="store_true", help="Skip llama-server launch (already running)")
    parser.add_argument("--model-profile", choices=sorted(MODEL_PROFILES.keys()), default=DEFAULT_MODEL_PROFILE,
                        help="Select a predefined local model profile")
    parser.add_argument("--model-path", help="Override GGUF model path for this run")
    parser.add_argument("--ngl", type=int, help="Override GPU layers for this run")
    parser.add_argument("--ctx", type=int, help="Override context window for this run")
    parser.add_argument("--benchmark", action="store_true", help="Run latency benchmark instead of interactive chat")
    parser.add_argument("--benchmark-runs", type=int, default=3, help="Number of benchmark runs")
    parser.add_argument("--benchmark-prompt", default="In one sentence, summarize why local-first AI can be useful.",
                        help="Prompt to use during benchmark mode")
    parser.add_argument("--no-kb", action="store_true", help="Disable fusional-knowledge-base bootstrap context")
    parser.add_argument("--kb-root", default="", help="Override knowledge-base root path for this run")
    parser.add_argument("--server", action="store_true", help="Run as OpenAI-compatible HTTP server (for OpenClaw/Telegram)")
    parser.add_argument("--server-port", type=int, default=8090, help="Port for server mode (default: 8090)")
    parser.add_argument("--server-host", default="127.0.0.1", help="HTTP bind address")
    args = parser.parse_args()
    if args.server:
        if not _FASTAPI_AVAILABLE:
            parser.error("Install the HTTP server dependencies")
        try:
            access = OwnerAccess(*(os.environ.get(key, ENV.get(key, "")) for key in
                                  ("CHRISTOPHER_ACCESS_ISSUER", "CHRISTOPHER_ACCESS_AUD",
                                   "CHRISTOPHER_OWNER_SUB")))
        except ValueError as exc:
            parser.error(str(exc))

    configure_model_runtime(
        profile=args.model_profile,
        model_path=args.model_path or "",
        ngl=args.ngl,
        ctx=args.ctx,
    )

    voice_mode = not args.chat and not args.benchmark and not args.server
    vad_mode = voice_mode and args.vad

    print("=" * 55)
    print("  Christopher — Local AI")
    mode_label = "BENCHMARK" if args.benchmark else ("SERVER" if args.server else ("VOICE" if voice_mode else "TEXT CHAT"))
    print(f"  Mode: {mode_label}")
    print(f"  Profile: {CURRENT_MODEL_PROFILE} ({MODEL_PROFILES[CURRENT_MODEL_PROFILE]['label']})")
    print(f"  Model: {os.path.basename(LLAMA_MODEL)} | GPU layers: {LLAMA_NGL} | ctx: {LLAMA_CTX}")
    print(f"  FusionAL: {BI_URL} / {API_URL} / {CONTENT_URL}")
    kb_context = ""
    kb_files_loaded = []
    if not args.no_kb and not args.server:
        kb_context, kb_files_loaded = load_knowledge_context(kb_root_override=args.kb_root)
    print(f"  KB context: {'loaded' if kb_context else 'not loaded'}")
    if voice_mode:
        print(f"  PulseAudio: {PULSE_SERVER}")
    if args.server:
        print(f"  Server: http://{args.server_host}:{args.server_port}/v1")
    print("=" * 55)
    print()

    if (not args.no_server) and is_server_reachable(timeout=2):
        print(f"⚡ Detected reachable llama-server at {LLAMA_SERVER_URL}; using existing instance.")
        args.no_server = True

    preflight_issues = validate_runtime(voice_mode=voice_mode, skip_server_start=args.no_server)
    if preflight_issues:
        print("⚠️  Runtime preflight found missing dependencies:")
        for issue in preflight_issues:
            print(f"   - {issue}")
        print("\nSet absolute paths in Christopher-AI/.env to override defaults.")
        if voice_mode or not args.no_server:
            print("Cannot continue in this mode until required binaries/models are available.")
            sys.exit(1)

    server_proc = None
    if not args.no_server:
        server_proc = start_llama_server()
        if not wait_for_server(timeout=90):
            print("❌ llama-server failed to start. Check your model path.")
            sys.exit(1)
    else:
        print("⚡ Using existing llama-server")

    if args.benchmark:
        run_benchmark(args.benchmark_prompt, args.benchmark_runs)
        if server_proc:
            print("Stopping llama-server...")
            server_proc.terminate()
            server_proc.wait()
        return

    if args.server:
        if not _FASTAPI_AVAILABLE:
            print("❌ fastapi/uvicorn not installed. Run: pip install fastapi uvicorn")
            sys.exit(1)
        loader = None if args.no_kb else lambda: load_knowledge_context(kb_root_override=args.kb_root)
        root = _expand(args.kb_root or KNOWLEDGE_BASE_ROOT) if loader and (args.kb_root or KNOWLEDGE_BASE_ROOT) else None
        app = build_server_app(access, loader, root)
        print(f"🦞 Christopher server ready — OpenClaw baseUrl: http://<host>:{args.server_port}/v1")
        try:
            uvicorn.run(app, host=args.server_host, port=args.server_port, log_level="warning")
        finally:
            if server_proc:
                print("Stopping llama-server...")
                server_proc.terminate()
                server_proc.wait()
        return

    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    if kb_context:
        kb_system_message = (
            "Use this project knowledge-base context as high-priority background facts. "
            "If user asks about current priorities/status, prefer this context over stale assumptions.\n\n"
            f"{kb_context}"
        )
        messages.append({"role": "system", "content": kb_system_message})
        logger.info(f"kb_context_loaded files={';'.join(kb_files_loaded)}")
    else:
        logger.info("kb_context_loaded files=none")
    tmpdir   = tempfile.mkdtemp(prefix="christopher-")

    logger.info(f"startup mode={'voice' if voice_mode else 'chat'} model={os.path.basename(LLAMA_MODEL)} ngl={LLAMA_NGL}")
    print("💬 Christopher is ready. Type 'quit' to exit.\n")

    try:
        while True:
            if voice_mode:
                if vad_mode:
                    user_input = listen_vad(tmpdir)
                else:
                    # Push-to-talk: Enter opens the mic window
                    try:
                        key = input("⏎  Enter to talk ('q' to quit): ").strip().lower()
                    except (EOFError, KeyboardInterrupt):
                        break
                    if key in ("q", "quit", "exit"):
                        break
                    user_input = listen(tmpdir)
                if not user_input:
                    print(" (quiet)")
                    continue
                logger.info("speech input received")
                print(f"👤 You: {user_input}")
                if user_input.lower().strip(".!?, ") in ("quit", "exit", "goodbye", "shut down", "stop listening"):
                    print("Christopher: Goodbye.")
                    speak("Goodbye.")
                    break
            else:
                try:
                    user_input = input("You: ").strip()
                except (EOFError, KeyboardInterrupt):
                    break
                if not user_input:
                    continue
                if user_input.lower() in ("quit", "exit", "bye"):
                    print("Christopher: Goodbye.")
                    break

            response = run_turn(messages, user_input, voice_mode)
            logger.info(f"response len={len(response)}")
            print(f"🤖 Christopher: {response}\n")

            if voice_mode:
                speak(response)

            if len(messages) > 20:
                # Keep system prompt + optional KB context (first 2) + last 10 turns
                head = messages[:2] if len(messages) > 1 and messages[1].get("role") == "system" else messages[:1]
                messages = head + messages[-10:]

    except KeyboardInterrupt:
        logger.info("shutdown keyboard_interrupt")
        print("\n\nShutting down...")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
        if server_proc:
            print("Stopping llama-server...")
            server_proc.terminate()
            server_proc.wait()


if __name__ == "__main__":
    main()
