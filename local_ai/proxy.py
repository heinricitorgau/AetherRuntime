#!/usr/bin/env python3
"""
local_ai/proxy.py
─────────────────
Anthropic API ↔ Ollama (OpenAI-compat) 格式轉換代理。
純 Python 標準庫，無需安裝任何套件。

claw 以 Anthropic 格式呼叫 → 本代理轉換 → Ollama 本地模型回應
→ 轉回 Anthropic 格式 → claw 收到回應

用法（通常由 run.sh 呼叫）：
    python3 local_ai/proxy.py --model qwen2.5-coder:14b --port 8082 --ollama-url http://localhost:11434
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen, build_opener, ProxyHandler

# 建立一個不使用任何系統 Proxy 的 opener，避免 Windows 上 urllib 錯誤地將 localhost 導向 VPN/Proxy
_no_proxy_opener = build_opener(ProxyHandler({}))


try:
    from prompt_loader import load_prompt_profile
    from checkers.check_c_answer import check_c_answer
    from repair_loop import append_checker_warnings, build_repair_prompt
    from rag.search_docs import format_context, search as search_rag
except ImportError:  # pragma: no cover - package import path used by tests
    from local_ai.prompt_loader import load_prompt_profile
    from local_ai.checkers.check_c_answer import check_c_answer
    from local_ai.repair_loop import append_checker_warnings, build_repair_prompt
    from local_ai.rag.search_docs import format_context, search as search_rag


# ── 設定 ──────────────────────────────────────────────────────────────────────

DEFAULT_PORT = 8082
DEFAULT_OLLAMA_URL = "http://localhost:11434"
DEFAULT_MODEL = "qwen2.5-coder:1.5b"
DEFAULT_OLLAMA_TIMEOUT = 300
DEFAULT_FIRST_TOKEN_TIMEOUT = 90
BENCHMARK_SAFE_MODELS: dict[str, tuple[int, int]] = {
    "qwen2.5-coder:3b": (300, 90),
}
DEFAULT_MAX_REPAIR_RETRIES = 1
HEARTBEAT_INTERVAL = 5
_DEBUG = os.environ.get("CLAW_DEBUG", "").strip() in ("1", "true", "yes")
_SSE_LOG = None  # set to an open binary file by _open_sse_log() when CLAW_DEBUG=1

_MAX_TOKENS_CAPS: dict[str, int] = {
    "small":  1536,
    "medium": 2048,
    "large":  4096,
}


def _model_size_class(model_name: str) -> str:
    m = re.search(r"[:\-_](\d+\.?\d*)b", model_name.lower())
    if m:
        size = float(m.group(1))
        if size <= 3:
            return "small"
        if size <= 13:
            return "medium"
    return "large"


def _get_effective_max_tokens(size_class: str, requested: int) -> int:
    cap = _MAX_TOKENS_CAPS.get(size_class, _MAX_TOKENS_CAPS["large"])
    return min(requested, cap)


_SMOKE_SYSTEM_PROMPT = "Reply with exactly OK."
_SMOKE_MAX_TOKENS = 64
_LIGHTWEIGHT_SYSTEM_PROMPT = (
    "You are a C programming assistant.\n"
    "Output exactly one complete C program.\n"
    "Do not explain.\n"
    "Do not use markdown fences."
)


def _open_sse_log() -> None:
    global _SSE_LOG
    log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "runtime", "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, "proxy.sse.log")
    try:
        _SSE_LOG = open(log_path, "wb")  # noqa: WPS515
        sys.stderr.write(f"[proxy:debug] SSE log: {log_path}\n")
    except OSError as exc:
        sys.stderr.write(f"[proxy:debug] could not open SSE log: {exc}\n")


class FirstTokenTimeoutError(Exception):
    pass


# Language used when a programming request names none. Override with
# CLAW_DEFAULT_LANGUAGE=c to restore the previous C-first behaviour.
DEFAULT_PROGRAMMING_LANGUAGE = (
    os.environ.get("CLAW_DEFAULT_LANGUAGE", "python").strip().lower() or "python"
)

DEFAULT_SYSTEM_PROMPT = (
    "你是離線終端機助理。"
    "請全程只使用繁體中文回答，不要混用英文、日文、韓文、越南文或其他語言。"
    "不要自己切換語言，也不要詢問是否要改用別的語言。"
    "請直接在對話中輸出答案，不要主動建立、修改或輸出成檔案，除非使用者明確要求你這樣做。"
    "如果使用者要求寫程式，請直接給正確答案。"
    "如果使用者沒有明確指定程式語言，預設輸出 Python 程式。"
    "如果使用者已經指定 Python、Java、C++ 或其他語言，就照使用者指定的語言回答。"
    "如果題目很簡單，例如要求輸出 1，請直接提供最短、正確的 Python 程式。"
    "不要離題，不要自我對話，不要補無關說明。"
    "如果使用者沒有特別指定格式，請優先用清楚、直接、適合終端機閱讀的方式回覆。"
)

PROGRAMMING_KEYWORDS = (
    "write a program",
    "write a c program",
    "program",
    "code",
    "coding",
    "function",
    "array",
    "matrix",
    "sort",
    "struct",
    "read n",
    "generate",
    "c語言",
    "程式",
    "寫一個程式",
    "寫程式",
    "函式",
    "陣列",
    "排序",
    "讀檔",
    "輸出",
)

LANGUAGE_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("c", ("c語言", "c 語言", "c程式", "c 程式", " c language", " in c", "write a c program", "language c")),
    ("c++", ("c++", "cpp", "c plus plus")),
    ("python", ("python", "py ")),
    ("java", ("java",)),
    ("javascript", ("javascript", "js ")),
    ("go", ("golang", "go language", " in go")),
    ("rust", ("rust",)),
)

C_FORBIDDEN_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\bstd::", "包含 C++ 命名空間 std::"),
    (r"\bcout\s*<<", "使用了 C++ 的 cout"),
    (r"\bcin\s*>>", "使用了 C++ 的 cin"),
    (r"\bclass\b", "使用了 C++ 的 class"),
    (r"\btemplate\s*<", "使用了 C++ 的 template"),
    (r"\bnamespace\b", "使用了 C++ 的 namespace"),
    (r"\bauto\b", "使用了 C++ 的 auto"),
    (r"\bvector\s*<", "使用了 C++ 的 vector"),
    (r"\bstring\b", "使用了 C++ string 型別"),
    (r"\.\.\.", "出現了 ...，疑似 C++ fold expression 或其他不合法內容"),
)
FUNCTION_DEF_PATTERN = re.compile(
    r"^\s*(?:static\s+)?(?:unsigned\s+|signed\s+|long\s+|short\s+)*"
    r"(?:void|int|double|float|char|size_t|bool|struct\s+\w+)\s+"
    r"(?P<name>[A-Za-z_]\w*)\s*\([^;{}]*\)\s*\{",
    re.MULTILINE,
)
FUNCTION_PROTO_PATTERN = re.compile(
    r"^\s*(?:static\s+)?(?:unsigned\s+|signed\s+|long\s+|short\s+)*"
    r"(?:void|int|double|float|char|size_t|bool|struct\s+\w+)\s+"
    r"(?P<name>[A-Za-z_]\w*)\s*\([^;{}]*\)\s*;",
    re.MULTILINE,
)
CALL_PATTERN = re.compile(r"\b([A-Za-z_]\w*)\s*\(")
CONTROL_KEYWORDS = {
    "if", "for", "while", "switch", "return", "sizeof",
}
KNOWN_LIBRARY_CALLS = {
    "printf", "scanf", "fprintf", "fscanf", "snprintf", "puts", "gets",
    "malloc", "calloc", "realloc", "free", "exit", "pow", "sqrt", "fabs",
    "strlen", "strcpy", "strcmp", "fopen", "fclose", "fgets", "fputs",
}


def _looks_like_series_math_program(user_text: str) -> bool:
    lowered = user_text.lower()
    series_markers = (
        "1/1!",
        "2^2",
        "n^2",
        "factorial",
        "階乘",
        "級數",
        "series",
    )
    return any(marker in lowered for marker in series_markers)


def _check_series_math_c_code(user_text: str, text: str) -> tuple[bool, str]:
    if not _looks_like_series_math_program(user_text):
        return True, ""

    code = _extract_code_block(text, "c")
    normalized = re.sub(r"\s+", " ", code)

    has_factorial = (
        "factorial(" in code
        or re.search(r"\b(?:fact|fac)\b", code)
        or re.search(r"\bproduct\b", code)
    )
    if not has_factorial:
        return False, "這題是階乘級數，但程式中看不到 factorial 或等價的階乘計算"

    has_square_sum = (
        re.search(r"\+=\s*[A-Za-z_]\w*\s*\*\s*[A-Za-z_]\w*", code)
        or "pow(" in code
    )
    if not has_square_sum:
        return False, "這題需要累加平方和，但程式中看不到 1^2 + 2^2 + ... 的累加邏輯"

    has_alternating = bool(
        re.search(r"\(-?1\)\s*\^\s*", normalized)
        or re.search(r"%\s*2", normalized)
        or re.search(r"&\s*1", normalized)
        or re.search(r"if\s*\([^)]*%[^)]*2", normalized)
    )
    has_plus_equal = "+=" in code
    has_minus_equal = "-=" in code
    if not (has_alternating or (has_plus_equal and has_minus_equal)):
        return False, "這題是交錯級數，但程式中看不到正負號交替的邏輯"

    if not re.search(r"\bfor\s*\(", code):
        return False, "這題通常需要迴圈逐項累加，但程式中看不到 for 迴圈"

    return True, ""


def _looks_like_score_distribution_program(user_text: str) -> bool:
    lowered = user_text.lower()
    markers = (
        "score distribution",
        "class average",
        "scores between 0 and 100",
        "show the score distribution",
        "average",
        "scores:",
        "學生",
        "成績",
        "分布",
        "平均",
    )
    return any(marker in lowered for marker in markers)


def _check_score_distribution_c_code(user_text: str, text: str) -> tuple[bool, str]:
    if not _looks_like_score_distribution_program(user_text):
        return True, ""

    code = _extract_code_block(text, "c")
    lowered = code.lower()

    if "hello, world" in lowered:
        return False, "這題要求讀取成績並統計分布，不能輸出 Hello, World!"

    if "scanf" not in code:
        return False, "這題需要讀入 n 和成績，程式中看不到 scanf"

    if "printf" not in code:
        return False, "這題需要印出分布與平均，程式中看不到 printf"

    if not re.search(r"\bfor\s*\(", code):
        return False, "這題需要用迴圈讀入與統計，程式中看不到 for 迴圈"

    has_average = (
        "average" in lowered
        or re.search(r"\bsum\b", lowered)
        or re.search(r"/\s*n\b", lowered)
    )
    if not has_average:
        return False, "這題需要計算平均，程式中看不到 sum/average 或除以 n 的邏輯"

    has_distribution = (
        re.search(r"/\s*10", code)
        or re.search(r"\bcount\s*\[", lowered)
        or re.search(r"\bbucket", lowered)
        or re.search(r"\bhist", lowered)
        or "100" in code
    )
    if not has_distribution:
        return False, "這題需要依分數區間統計分布，程式中看不到分桶或區間計數邏輯"

    return True, ""


# ── Anthropic → OpenAI 格式轉換 ───────────────────────────────────────────────

def _flatten_message_content(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type", "")
            if btype == "text":
                parts.append(str(block.get("text", "")))
            elif btype == "tool_result":
                inner = block.get("content", [])
                if isinstance(inner, str):
                    parts.append(inner)
                elif isinstance(inner, list):
                    for inner_block in inner:
                        if isinstance(inner_block, dict) and inner_block.get("type") == "text":
                            parts.append(str(inner_block.get("text", "")))
        return "\n".join(parts)
    return ""


def _latest_user_text(body: dict) -> str:
    for msg in reversed(body.get("messages", [])):
        if msg.get("role") == "user":
            return _flatten_message_content(msg.get("content", ""))
    return ""


def _looks_like_programming_request(text: str) -> bool:
    lowered = f" {text.lower()} "
    if any(keyword in lowered for keyword in PROGRAMMING_KEYWORDS):
        return True
    return bool(re.search(r"\b(int|double|float|printf|scanf|main|struct|typedef)\b", lowered))


def _detect_explicit_language(text: str) -> str | None:
    lowered = f" {text.lower()} "
    for language, patterns in LANGUAGE_PATTERNS:
        if any(pattern in lowered for pattern in patterns):
            return language
    # "請用 C 寫…" / "用c寫" — bare "C" after 用 (but not C++ / C#).
    if re.search(r"用\s*c(?![a-z0-9+#])", lowered):
        return "c"
    return None


def _programming_mode_instruction(user_text: str) -> str | None:
    if not _looks_like_programming_request(user_text):
        return None
    explicit_language = _detect_explicit_language(user_text)
    if explicit_language is None and DEFAULT_PROGRAMMING_LANGUAGE == "python":
        return (
            "這是一題程式設計題。"
            "請直接輸出一份完整、可執行的 Python 3 程式。"
            "除非使用者明確要求說明，否則只輸出一個 ```python 程式碼區塊，不要加前言、結語、道歉或多餘解釋。"
            "不要輸出偽代碼，不要輸出錯誤或未完成的程式。"
        )
    if (explicit_language or DEFAULT_PROGRAMMING_LANGUAGE) == "c":
        return (
            "這是一題程式設計題。"
            "請直接輸出一份完整、可編譯、可執行的 C 語言程式。"
            "除非使用者明確要求說明，否則只輸出一個 ```c 程式碼區塊，不要加前言、結語、道歉或多餘解釋。"
            "不要輸出偽代碼，不要輸出錯誤或未完成的程式。"
        )
    return (
        f"這是一題程式設計題。使用者已指定 {explicit_language}。"
        f"請直接輸出一份完整、可執行的 {explicit_language} 程式。"
        "除非使用者明確要求說明，否則只輸出一個程式碼區塊，不要加前言、結語或多餘解釋。"
    )


def _rag_context_instruction(user_text: str) -> str | None:
    enabled = os.environ.get("CLAW_RAG_ENABLED", "").strip().lower()
    if enabled not in ("1", "true", "yes", "on"):
        return None
    try:
        top_k = int(os.environ.get("CLAW_RAG_TOP_K", "5"))
    except ValueError:
        top_k = 5
    results = search_rag(user_text, top_k=top_k)
    context = format_context(results)
    if not context:
        return None
    return (
        "以下是離線本地 RAG 文件檢索結果。請優先根據這些片段回答；"
        "若片段不足，請明確說明限制，不要聲稱已上網查詢。\n\n"
        f"{context}"
    )


def _detect_programming_language(user_text: str) -> str | None:
    if not _looks_like_programming_request(user_text):
        return None
    explicit_language = _detect_explicit_language(user_text)
    if explicit_language is None:
        return DEFAULT_PROGRAMMING_LANGUAGE
    return explicit_language


def _extract_code_block(text: str, language: str | None = None) -> str:
    pattern = r"```(?P<lang>[^\n`]*)\n(?P<code>.*?)```"
    matches = list(re.finditer(pattern, text, re.DOTALL))
    if not matches:
        return text.strip()

    if language:
        for match in matches:
            fenced_lang = match.group("lang").strip().lower()
            if fenced_lang == language.lower():
                return match.group("code").strip()
    return matches[0].group("code").strip()


def _find_c_compiler() -> str | None:
    for candidate in ("cc", "gcc", "clang"):
        compiler = shutil.which(candidate)
        if compiler:
            return compiler
    return None


def _static_check_c_code(text: str) -> tuple[bool, str]:
    code = _extract_code_block(text, "c")
    for pattern, message in C_FORBIDDEN_PATTERNS:
        if re.search(pattern, code):
            return False, message

    if not re.search(r"\bmain\s*\(", code):
        return False, "缺少 main 函式"

    defined_functions = {match.group("name") for match in FUNCTION_DEF_PATTERN.finditer(code)}
    declared_functions = {match.group("name") for match in FUNCTION_PROTO_PATTERN.finditer(code)}

    calls = set()
    for match in CALL_PATTERN.finditer(code):
        name = match.group(1)
        if name in CONTROL_KEYWORDS:
            continue
        calls.add(name)

    unresolved_calls = sorted(
        name for name in calls
        if name not in defined_functions
        and name not in declared_functions
        and name not in KNOWN_LIBRARY_CALLS
    )
    if unresolved_calls:
        return False, f"可能有未宣告或未定義的函式：{', '.join(unresolved_calls[:6])}"

    return True, ""


def _compile_check_c_code(user_text: str, text: str) -> tuple[bool, str]:
    static_ok, static_error = _static_check_c_code(text)
    if not static_ok:
        return False, static_error

    code = _extract_code_block(text, "c")
    if _looks_like_programming_request(user_text) and "hello, world" in code.lower():
        return False, "這是作業題，不可以只回 Hello, World!"

    semantic_ok, semantic_error = _check_series_math_c_code(user_text, text)
    if not semantic_ok:
        return False, semantic_error

    score_ok, score_error = _check_score_distribution_c_code(user_text, text)
    if not score_ok:
        return False, score_error

    compiler = _find_c_compiler()
    if compiler is None:
        return True, "no local C compiler found; skipped syntax check"

    code = _extract_code_block(text, "c")
    with tempfile.NamedTemporaryFile("w", suffix=".c", delete=False, encoding="utf-8") as handle:
        handle.write(code)
        path = handle.name

    try:
        result = subprocess.run(
            [compiler, "-std=c11", "-fsyntax-only", path],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except Exception as exc:
        return False, f"compile check failed to run: {exc}"
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass

    if result.returncode == 0:
        return True, ""
    return False, (result.stderr or result.stdout).strip()


def _ollama_api_chat_payload(oai_payload: dict) -> dict:
    payload = {
        "model": oai_payload["model"],
        "messages": oai_payload.get("messages", []),
        "stream": False,
        "options": {},
    }
    if "temperature" in oai_payload:
        payload["options"]["temperature"] = oai_payload["temperature"]
    if "max_tokens" in oai_payload:
        payload["options"]["num_predict"] = oai_payload["max_tokens"]
    if not payload["options"]:
        payload.pop("options")
    return payload


def _ollama_api_chat_to_openai_response(ollama_data: dict, model: str) -> dict:
    content_text = ollama_data.get("message", {}).get("content", "")
    done_reason = ollama_data.get("done_reason", "stop")
    prompt_eval_count = ollama_data.get("prompt_eval_count", 0)
    eval_count = ollama_data.get("eval_count", 0)
    return {
        "id": "chatcmpl_" + uuid.uuid4().hex[:24],
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": content_text},
            "finish_reason": done_reason,
        }],
        "usage": {
            "prompt_tokens": prompt_eval_count,
            "completion_tokens": eval_count,
            "total_tokens": prompt_eval_count + eval_count,
        },
    }


def _request_ollama_completion(
    oai_payload: dict, ollama_url: str, timeout: int = DEFAULT_OLLAMA_TIMEOUT
) -> dict:
    non_streaming_payload = dict(oai_payload)
    non_streaming_payload["stream"] = False
    openai_req = Request(
        f"{ollama_url}/v1/chat/completions",
        data=json.dumps(non_streaming_payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer ollama",
        },
        method="POST",
    )
    _log_outbound_request(
        path="sync:/v1/chat/completions",
        model=str(non_streaming_payload.get("model", "")),
        stream=False,
        request_timeout=timeout,
        first_token_timeout=None,
    )
    request_start = time.monotonic()
    sys.stderr.write(f"[proxy-debug] request_start={request_start:.6f} path=sync:/v1/chat/completions\n")
    try:
        resp = _no_proxy_opener.open(openai_req, timeout=timeout)
    except HTTPError as exc:
        if exc.code != 404:
            raise
        resp = None
    except (URLError, TimeoutError, socket.timeout) as exc:
        sys.stderr.write(
            "[proxy-timeout] kind=connection_open\n"
            f"effective_request_timeout={timeout}\n"
            "effective_first_token_timeout=None\n"
            f"exception={exc!r}\n"
            f"{traceback.format_exc()}\n"
        )
        raise
    if resp is not None:
        with resp:
            _log_response_socket_timeout(resp, path="sync:/v1/chat/completions")
            try:
                raw_resp = resp.read()
            except (TimeoutError, socket.timeout) as exc:
                sys.stderr.write(
                    "[proxy-timeout] kind=full_response_read\n"
                    f"effective_request_timeout={timeout}\n"
                    "effective_first_token_timeout=None\n"
                    f"exception={exc!r}\n"
                    f"{traceback.format_exc()}\n"
                )
                raise
        request_end = time.monotonic()
        sys.stderr.write(
            f"[proxy-debug] request_end={request_end:.6f} "
            f"elapsed={request_end - request_start:.3f}s path=sync:/v1/chat/completions\n"
        )
        if _DEBUG:
            sys.stderr.write(f"[proxy:debug] ollama /v1 raw response (first 500): {raw_resp[:500]!r}\n")
        return json.loads(raw_resp)

    api_payload = _ollama_api_chat_payload(non_streaming_payload)
    api_req = Request(
        f"{ollama_url}/api/chat",
        data=json.dumps(api_payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    _log_outbound_request(
        path="sync:/api/chat",
        model=str(non_streaming_payload.get("model", "")),
        stream=False,
        request_timeout=timeout,
        first_token_timeout=None,
    )
    request_start = time.monotonic()
    sys.stderr.write(f"[proxy-debug] request_start={request_start:.6f} path=sync:/api/chat\n")
    try:
        resp = _no_proxy_opener.open(api_req, timeout=timeout)
    except (URLError, TimeoutError, socket.timeout) as exc:
        sys.stderr.write(
            "[proxy-timeout] kind=connection_open\n"
            f"effective_request_timeout={timeout}\n"
            "effective_first_token_timeout=None\n"
            f"exception={exc!r}\n"
            f"{traceback.format_exc()}\n"
        )
        raise
    with resp:
        _log_response_socket_timeout(resp, path="sync:/api/chat")
        try:
            raw_resp = resp.read()
        except (TimeoutError, socket.timeout) as exc:
            sys.stderr.write(
                "[proxy-timeout] kind=full_response_read\n"
                f"effective_request_timeout={timeout}\n"
                "effective_first_token_timeout=None\n"
                f"exception={exc!r}\n"
                f"{traceback.format_exc()}\n"
            )
            raise
    request_end = time.monotonic()
    sys.stderr.write(
        f"[proxy-debug] request_end={request_end:.6f} "
        f"elapsed={request_end - request_start:.3f}s path=sync:/api/chat\n"
    )
    if _DEBUG:
        sys.stderr.write(f"[proxy:debug] ollama /api/chat raw response (first 500): {raw_resp[:500]!r}\n")
    ollama_data = json.loads(raw_resp)
    return _ollama_api_chat_to_openai_response(ollama_data, oai_payload["model"])


def _open_ollama_stream(
    oai_payload: dict, ollama_url: str, timeout: int = DEFAULT_OLLAMA_TIMEOUT
):
    """開啟一個對 Ollama /v1/chat/completions 的串流連線，回傳檔案物件。"""
    streaming_payload = dict(oai_payload)
    streaming_payload["stream"] = True
    req = Request(
        f"{ollama_url}/v1/chat/completions",
        data=json.dumps(streaming_payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer ollama",
            "Accept": "text/event-stream",
        },
        method="POST",
    )
    _log_outbound_request(
        path="stream:/v1/chat/completions",
        model=str(streaming_payload.get("model", "")),
        stream=True,
        request_timeout=timeout,
        first_token_timeout=timeout,
    )
    request_start = time.monotonic()
    sys.stderr.write(f"[proxy-debug] request_start={request_start:.6f} path=stream:/v1/chat/completions\n")
    try:
        response = _no_proxy_opener.open(req, timeout=timeout)
    except (URLError, TimeoutError, socket.timeout) as exc:
        sys.stderr.write(
            "[proxy-timeout] kind=connection_open\n"
            f"effective_request_timeout={timeout}\n"
            f"effective_first_token_timeout={timeout}\n"
            f"exception={exc!r}\n"
            f"{traceback.format_exc()}\n"
        )
        raise
    _log_response_socket_timeout(response, path="stream:/v1/chat/completions")
    return response


def _set_socket_timeout(response, timeout: float):
    try:
        sock = getattr(getattr(response, "fp", None), "raw", None)
        if sock and hasattr(sock, "_sock"):
            sock._sock.settimeout(timeout)
            sys.stderr.write(
                f"[proxy-debug] socket.settimeout={timeout} "
                f"socket_timeout_after={sock._sock.gettimeout()}\n"
            )
    except Exception:
        sys.stderr.write(
            f"[proxy-debug] socket.settimeout failed timeout={timeout}\n"
            f"{traceback.format_exc()}\n"
        )


def _response_socket_timeout(response) -> object:
    try:
        sock = getattr(getattr(response, "fp", None), "raw", None)
        if sock and hasattr(sock, "_sock"):
            return sock._sock.gettimeout()
    except Exception:
        return "unavailable"
    return "unavailable"


def _log_response_socket_timeout(response, path: str) -> None:
    sys.stderr.write(
        f"[proxy-debug] urllib_timeout_object={_response_socket_timeout(response)!r} "
        f"path={path}\n"
    )


def _log_outbound_request(
    *,
    path: str,
    model: str,
    stream: bool,
    request_timeout: int,
    first_token_timeout: int | None,
) -> None:
    sys.stderr.write(
        "[proxy-debug]\n"
        f"request_timeout={request_timeout}\n"
        f"first_token_timeout={first_token_timeout}\n"
        f"stream={stream}\n"
        f"path={path}\n"
        f"model={model}\n"
        f"socket_default_timeout={socket.getdefaulttimeout()!r}\n"
        f"urllib_timeout_arg={request_timeout}\n"
    )


def _max_repair_retries() -> int:
    """Read CLAW_MAX_REPAIR_RETRIES; unparseable values fall back to the default.

    Parsed per request, so a typo must not turn every C-repair request into a
    500 — it degrades to DEFAULT_MAX_REPAIR_RETRIES, like the other CLAW_*
    numeric settings. Negative values are clamped to 0 (no repair attempts).
    """
    raw = os.environ.get("CLAW_MAX_REPAIR_RETRIES", "").strip()
    if not raw:
        return DEFAULT_MAX_REPAIR_RETRIES
    try:
        return max(0, int(raw))
    except ValueError:
        sys.stderr.write(
            f"[proxy] ignoring invalid CLAW_MAX_REPAIR_RETRIES={raw!r}; "
            f"using {DEFAULT_MAX_REPAIR_RETRIES}\n"
        )
        return DEFAULT_MAX_REPAIR_RETRIES


def _repair_c_response(
    user_text: str,
    oai_payload: dict,
    initial_response: dict,
    ollama_url: str,
    timeout: int = DEFAULT_OLLAMA_TIMEOUT,
) -> dict:
    repair_flow_start = time.monotonic()
    current_response = initial_response
    max_attempts = _max_repair_retries()
    best_response = current_response
    best_check = {"ok": False, "score": -1.0, "issues": [], "suggestions": []}
    sys.stderr.write(
        f"[proxy-repair] flow_start={repair_flow_start:.6f} "
        f"max_repair_retries={max_attempts}\n"
    )
    for attempt_index in range(max_attempts + 1):
        attempt_label = "initial" if attempt_index == 0 else f"repair_{attempt_index}"
        attempt_start = time.monotonic()
        sys.stderr.write(
            f"[proxy-repair] attempt_start={attempt_start:.6f} "
            f"attempt={attempt_label}\n"
        )
        content_text = current_response.get("choices", [{}])[0].get("message", {}).get("content", "")
        check = check_c_answer(content_text, user_text)
        attempt_end = time.monotonic()
        sys.stderr.write(
            f"[proxy-repair] attempt_end={attempt_end:.6f} "
            f"attempt={attempt_label} elapsed={attempt_end - attempt_start:.3f}s "
            f"ok={check.get('ok')} score={check.get('score', 0)} "
            f"issues={len(check.get('issues', []))} suggestions={len(check.get('suggestions', []))}\n"
        )
        sys.stderr.write(
            f"[proxy-repair] issues={json.dumps(check.get('issues', []), ensure_ascii=False)} "
            f"suggestions={json.dumps(check.get('suggestions', []), ensure_ascii=False)} "
            f"attempt={attempt_label}\n"
        )
        if check.get("score", 0) >= best_check.get("score", 0):
            best_response = current_response
            best_check = check
        if check.get("ok"):
            flow_end = time.monotonic()
            sys.stderr.write(
                f"[proxy-repair] flow_end={flow_end:.6f} "
                f"elapsed={flow_end - repair_flow_start:.3f}s result=accepted "
                f"attempt={attempt_label}\n"
            )
            return current_response
        if attempt_index >= max_attempts:
            break

        sys.stderr.write(
            f"[proxy-repair] retry_scheduled next_attempt=repair_{attempt_index + 1} "
            f"reason=checker_failed score={check.get('score', 0)}\n"
        )

        repair_messages = list(oai_payload.get("messages", []))
        repair_messages.append({"role": "assistant", "content": content_text})
        repair_messages.append({
            "role": "user",
            "content": build_repair_prompt(user_text, content_text, check),
        })
        repair_payload = dict(oai_payload)
        repair_payload["messages"] = repair_messages
        repair_payload["stream"] = False
        repair_payload["temperature"] = 0.0
        current_response = _request_ollama_completion(repair_payload, ollama_url, timeout)

    content_text = best_response.get("choices", [{}])[0].get("message", {}).get("content", "")
    best_response = dict(best_response)
    best_response["choices"] = list(best_response.get("choices", []))
    if best_response["choices"]:
        choice = dict(best_response["choices"][0])
        message = dict(choice.get("message", {}))
        message["content"] = append_checker_warnings(content_text, best_check)
        choice["message"] = message
        best_response["choices"][0] = choice
    flow_end = time.monotonic()
    sys.stderr.write(
        f"[proxy-repair] flow_end={flow_end:.6f} "
        f"elapsed={flow_end - repair_flow_start:.3f}s result=best_effort "
        f"score={best_check.get('score', 0)}\n"
    )
    return best_response


def anthropic_to_openai(body: dict, model: str, default_system_prompt: str | None = None) -> dict:
    """將 Anthropic /v1/messages 請求轉換為 OpenAI /v1/chat/completions 格式。"""
    messages: list[dict] = []

    # system prompt
    system = body.get("system")
    system_parts: list[str] = []
    if system:
        if isinstance(system, list):
            text = " ".join(b.get("text", "") for b in system if isinstance(b, dict))
        else:
            text = str(system)
        if text.strip():
            system_parts.append(text.strip())
    if default_system_prompt and default_system_prompt.strip():
        system_parts.append(default_system_prompt.strip())
    programming_instruction = _programming_mode_instruction(_latest_user_text(body))
    if programming_instruction:
        system_parts.append(programming_instruction)
    rag_instruction = _rag_context_instruction(_latest_user_text(body))
    if rag_instruction:
        system_parts.append(rag_instruction)
    if system_parts:
        messages.append({"role": "system", "content": "\n\n".join(system_parts)})

    # 歷史訊息
    for msg in body.get("messages", []):
        role = msg.get("role", "user")
        content = msg.get("content", "")

        if isinstance(content, str):
            messages.append({"role": role, "content": content})
        elif isinstance(content, list):
            # 把所有 text 塊合併；tool_result/tool_use 簡化為文字
            parts: list[str] = []
            for block in content:
                btype = block.get("type", "")
                if btype == "text":
                    parts.append(block.get("text", ""))
                elif btype == "tool_result":
                    inner = block.get("content", [])
                    if isinstance(inner, list):
                        for ib in inner:
                            if ib.get("type") == "text":
                                parts.append(f"[Tool result] {ib.get('text','')}")
                    elif isinstance(inner, str):
                        parts.append(f"[Tool result] {inner}")
                elif btype == "tool_use":
                    inp = json.dumps(block.get("input", {}))
                    parts.append(f"[Tool call: {block.get('name','')}({inp})]")
            messages.append({"role": role, "content": "\n".join(parts)})

    payload: dict = {
        "model": model,
        "messages": messages,
        "stream": body.get("stream", False),
    }
    if "max_tokens" in body:
        payload["max_tokens"] = body["max_tokens"]
    if "temperature" in body:
        payload["temperature"] = body["temperature"]
    else:
        payload["temperature"] = 0.1

    return payload


# ── OpenAI → Anthropic 格式轉換（非串流）────────────────────────────────────

def openai_to_anthropic(oai: dict, model: str) -> dict:
    """將 OpenAI chat.completion 回應轉換為 Anthropic Messages 格式。"""
    msg_id = "msg_" + uuid.uuid4().hex[:24]
    choice = oai.get("choices", [{}])[0]
    content_text = choice.get("message", {}).get("content", "")
    finish = choice.get("finish_reason", "stop")
    stop_reason = "end_turn" if finish in ("stop", None) else finish

    usage = oai.get("usage", {})
    return {
        "id": msg_id,
        "type": "message",
        "role": "assistant",
        "content": [{"type": "text", "text": content_text}],
        "model": model,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": usage.get("prompt_tokens", 0),
            "output_tokens": usage.get("completion_tokens", 0),
        },
    }


# ── SSE 串流轉換 ──────────────────────────────────────────────────────────────

def _iter_sse_lines(response):
    """從 urllib response 逐行讀取 SSE 行。

    urllib 的 __iter__ 使用 readline()，但回傳 bytes 可能包含多行或
    不完整行。這裡用 readline() 搭配 buffer 確保每次 yield 一行完整文字。
    """
    buf = b""
    while True:
        chunk = response.read(4096)
        if not chunk:
            # 處理殘留 buffer
            if buf:
                for part in buf.split(b"\n"):
                    line = part.decode("utf-8", errors="replace").strip()
                    if line:
                        yield line
            break
        buf += chunk
        while b"\n" in buf:
            raw_line, buf = buf.split(b"\n", 1)
            line = raw_line.decode("utf-8", errors="replace").strip()
            if line:
                yield line


def stream_openai_to_anthropic(ollama_response, model: str, first_token_timeout: int, full_timeout: int, debug: bool):
    """
    把 Ollama 的 OpenAI-compat SSE 串流轉換為 Anthropic SSE 串流。
    每次 yield 一行已編碼的 bytes。
    """
    msg_id = "msg_" + uuid.uuid4().hex[:24]

    def sse_line(event: str, data: dict) -> bytes:
        return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()

    # message_start
    yield sse_line("message_start", {
        "type": "message_start",
        "message": {
            "id": msg_id, "type": "message", "role": "assistant",
            "content": [], "model": model,
            "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0},
        }
    })
    # content_block_start
    yield sse_line("content_block_start", {
        "type": "content_block_start",
        "index": 0,
        "content_block": {"type": "text", "text": ""},
    })

    output_tokens = 0
    total_chars = 0
    finish_reason = "end_turn"
    debug_chunks: list[str] = []
    
    t_start = time.monotonic()
    t_first_token = None
    last_heartbeat = t_start

    for line in _iter_sse_lines(ollama_response):
        now = time.monotonic()
        if t_first_token is None and (now - t_start) > first_token_timeout:
            raise FirstTokenTimeoutError(f"model produced no tokens before first-token timeout ({first_token_timeout}s)")
            
        if debug and (now - last_heartbeat) >= HEARTBEAT_INTERVAL:
            if t_first_token is None:
                sys.stderr.write(f"[proxy] waiting for first token... ({now - t_start:.0f}s)\n")
            else:
                sys.stderr.write(f"[proxy] stream chars={total_chars}\n")
            last_heartbeat = now
        # Ollama SSE 格式：以 "data: " 開頭；跳過 "event:" 行和空行
        if line.startswith("data: "):
            payload_str = line[6:]
        elif line.startswith("{"):
            # 某些 Ollama 版本直接輸出 raw JSON（無 data: 前綴）
            payload_str = line
        else:
            continue

        if payload_str == "[DONE]":
            break
        try:
            chunk = json.loads(payload_str)
        except json.JSONDecodeError:
            if _DEBUG:
                sys.stderr.write(f"[proxy:debug] skip unparseable chunk: {line[:120]!r}\n")
            continue

        choices = chunk.get("choices", [])
        if not choices:
            # Ollama /api/chat 格式（備用）：直接包含 message.content
            msg_content = chunk.get("message", {}).get("content", "")
            if msg_content:
                if t_first_token is None:
                    t_first_token = time.monotonic()
                    sys.stderr.write(
                        f"[proxy-debug] first_token_received={t_first_token:.6f} "
                        f"elapsed={t_first_token - t_start:.3f}s path=stream\n"
                    )
                    _set_socket_timeout(ollama_response, full_timeout)
                output_tokens += 1
                total_chars += len(msg_content)
                if debug and len(debug_chunks) < 5:
                    debug_chunks.append(msg_content)
                yield sse_line("content_block_delta", {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": msg_content},
                })
            if chunk.get("done"):
                break
            continue

        delta = choices[0].get("delta", {})
        text_delta = delta.get("content", "")
        fr = choices[0].get("finish_reason")
        if fr:
            finish_reason = "end_turn" if fr in ("stop", None) else fr

        if text_delta:
            if t_first_token is None:
                t_first_token = time.monotonic()
                sys.stderr.write(
                    f"[proxy-debug] first_token_received={t_first_token:.6f} "
                    f"elapsed={t_first_token - t_start:.3f}s path=stream\n"
                )
                _set_socket_timeout(ollama_response, full_timeout)
            output_tokens += 1
            total_chars += len(text_delta)
            if debug and len(debug_chunks) < 5:
                debug_chunks.append(text_delta)
            yield sse_line("content_block_delta", {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": text_delta},
            })

    if debug:
        duration = time.monotonic() - t_start
        latency = (t_first_token - t_start) if t_first_token else duration
        if debug_chunks:
            sys.stderr.write(f"[proxy:debug] first {len(debug_chunks)} emitted text chunks: {debug_chunks!r}\n")
        sys.stderr.write(f"[proxy:debug] stream metrics - first token latency: {latency:.1f}s, total duration: {duration:.1f}s, total chars: {total_chars}\n")
    request_end = time.monotonic()
    sys.stderr.write(
        f"[proxy-debug] request_end={request_end:.6f} "
        f"elapsed={request_end - t_start:.3f}s path=stream\n"
    )
        
    if total_chars == 0:
        sys.stderr.write("[proxy] empty stream response — Ollama returned no text\n")
        yield _mid_stream_error_trailer("empty model stream response")
        return

    # content_block_stop
    yield sse_line("content_block_stop", {"type": "content_block_stop", "index": 0})
    # message_delta
    yield sse_line("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": finish_reason, "stop_sequence": None},
        "usage": {"output_tokens": output_tokens},
    })
    # message_stop
    yield sse_line("message_stop", {"type": "message_stop"})


def _mid_stream_error_trailer(error_text: str = "上游連線中斷") -> bytes:
    """串流開始後如果上游中斷，用這段 SSE 事件把客戶端收尾到乾淨狀態。

    客戶端不需要這個 trailer 就能解析完畢，但少了它會出現 stop_reason 永遠為 None
    的鬼魂 message；補上 message_delta + message_stop 可讓客戶端穩定重設狀態。
    """
    delta = {
        "type": "message_delta",
        "delta": {"stop_reason": "error", "stop_sequence": None},
        "usage": {"output_tokens": 0},
    }
    error_block = {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "text_delta", "text": f"\n[proxy] {error_text}"},
    }
    pieces = [
        f"event: content_block_delta\ndata: {json.dumps(error_block, ensure_ascii=False)}\n\n",
        "event: content_block_stop\ndata: {\"type\":\"content_block_stop\",\"index\":0}\n\n",
        f"event: message_delta\ndata: {json.dumps(delta, ensure_ascii=False)}\n\n",
        "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n",
    ]
    return "".join(pieces).encode("utf-8")


def text_to_anthropic_sse(text: str, model: str):
    msg_id = "msg_" + uuid.uuid4().hex[:24]

    def sse_line(event: str, data: dict) -> bytes:
        return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()

    yield sse_line("message_start", {
        "type": "message_start",
        "message": {
            "id": msg_id,
            "type": "message",
            "role": "assistant",
            "content": [],
            "model": model,
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0},
        },
    })
    yield sse_line("content_block_start", {
        "type": "content_block_start",
        "index": 0,
        "content_block": {"type": "text", "text": ""},
    })
    if text:
        yield sse_line("content_block_delta", {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": text},
        })
    yield sse_line("content_block_stop", {"type": "content_block_stop", "index": 0})
    yield sse_line("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": "end_turn", "stop_sequence": None},
        "usage": {"output_tokens": max(1, len(text.split())) if text else 0},
    })
    yield sse_line("message_stop", {"type": "message_stop"})


# ── HTTP 請求處理器 ───────────────────────────────────────────────────────────

class ProxyHandler(BaseHTTPRequestHandler):
    """處理所有 HTTP 請求的代理。"""

    ollama_url: str = DEFAULT_OLLAMA_URL
    local_model: str = DEFAULT_MODEL
    ollama_model: str = DEFAULT_MODEL
    default_system_prompt: str = DEFAULT_SYSTEM_PROMPT
    ollama_timeout: int = DEFAULT_OLLAMA_TIMEOUT
    first_token_timeout: int = DEFAULT_FIRST_TOKEN_TIMEOUT
    smoke_test: bool = False

    def log_message(self, fmt: str, *args) -> None:  # 簡化日誌
        sys.stderr.write(f"[proxy] {fmt % args}\n")

    def _send_json_error(self, code: int, message: str) -> None:
        body = json.dumps(
            {"error": message}, ensure_ascii=False
        ).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        """健康檢查端點。"""
        if self.path in ("/health", "/"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"status": "ok", "model": self.local_model}).encode())
        elif self.path == "/config":
            body = json.dumps(
                {
                    "model": self.local_model,
                    "configured_model": self.local_model,
                    "configured_ollama_model": self.ollama_model,
                    "full_timeout": self.ollama_timeout,
                    "first_token_timeout": self.first_token_timeout,
                    "configured_full_timeout": self.ollama_timeout,
                    "effective_request_timeout": self.ollama_timeout,
                    "effective_first_token_timeout": self.first_token_timeout,
                    "stream_mode": False,
                    "force_non_stream": os.environ.get("CLAW_FORCE_NON_STREAM", "") == "1",
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            self._send_json_error(400, "請求內容不是合法的 JSON")
            return

        if self.path in ("/v1/messages",):
            self._handle_messages(body)
        else:
            self._send_json_error(404, f"未知的端點：{self.path}")

    def _handle_messages(self, body: dict) -> None:
        configured_model = self.ollama_model
        requested_model = str(body.get("model") or "").strip()
        effective_model = requested_model or configured_model
        body["model"] = effective_model

        if os.environ.get("CLAW_DISABLE_TOOLS", "") == "1":
            body.pop("tools", None)
            body.pop("tool_choice", None)
            if _DEBUG:
                sys.stderr.write("[proxy:debug] CLAW_DISABLE_TOOLS: stripped tools/tool_choice\n")

        _smoke_mode = self.smoke_test or os.environ.get("CLAW_SMOKE_TEST", "") == "1"
        if _smoke_mode:
            body["system"] = _SMOKE_SYSTEM_PROMPT
            sys.stderr.write("[proxy] smoke system prompt override enabled\n")
        elif os.environ.get("CLAW_LIGHTWEIGHT_EVAL", "") == "1":
            body["system"] = _LIGHTWEIGHT_SYSTEM_PROMPT
            sys.stderr.write("[proxy] lightweight eval system prompt override enabled\n")

        incoming_stream = body.get("stream", False)
        claw_force_non_stream = os.environ.get("CLAW_FORCE_NON_STREAM", "")
        force_non_stream = claw_force_non_stream == "1"
        if force_non_stream and incoming_stream:
            body["stream"] = False
            sys.stderr.write("[proxy] force non-stream mode enabled\n")

        streaming = body.get("stream", False)
        selected_path = "sync" if not streaming else "stream"
        sys.stderr.write(
            f"[proxy] incoming stream={incoming_stream}, "
            f"CLAW_FORCE_NON_STREAM={claw_force_non_stream}, "
            f"effective stream={streaming}, "
            f"selected path={selected_path}\n"
        )

        requested_max_tokens = body.get("max_tokens")
        if requested_max_tokens is not None:
            if _smoke_mode:
                effective_max_tokens = min(requested_max_tokens, _SMOKE_MAX_TOKENS)
            else:
                size_class = _model_size_class(effective_model)
                effective_max_tokens = _get_effective_max_tokens(size_class, requested_max_tokens)
            if effective_max_tokens < requested_max_tokens:
                sys.stderr.write(
                    f"[proxy] clamped max_tokens: requested={requested_max_tokens}"
                    f" effective={effective_max_tokens}\n"
                )
            body["max_tokens"] = effective_max_tokens
            if _DEBUG:
                sys.stderr.write(f"[proxy:debug] effective_max_tokens={effective_max_tokens}\n")

        if _DEBUG:
            _tools = body.get("tools") or []
            _first_user = _latest_user_text(body)[:120].replace("\n", " ")
            sys.stderr.write(
                f"[proxy:debug] /v1/messages keys={list(body.keys())}"
                f" model={body.get('model', '(none)')!r} stream={streaming}"
                f" max_tokens={body.get('max_tokens', '(none)')}"
                f" tools={len(_tools)} tool_choice={body.get('tool_choice', '(none)')!r}"
                f" system={'yes' if body.get('system') else 'no'}"
                f" first_user={_first_user!r}"
                f" ollama_url={self.ollama_url} ollama_model={self.ollama_model}\n"
            )
        sys.stderr.write(
            "[proxy-model] "
            f"configured_model={configured_model} "
            f"requested_model={requested_model or '(none)'} "
            f"effective_model={effective_model}\n"
        )
        latest_user_text = _latest_user_text(body)
        oai_payload = anthropic_to_openai(body, effective_model, self.default_system_prompt)
        requested_language = _detect_programming_language(latest_user_text)
        skip_repair = bool(body.get("claw_skip_repair", False))
        needs_c_repair = (requested_language == "c") and not self.smoke_test and not skip_repair
        if skip_repair:
            sys.stderr.write("[proxy-repair] skipped reason=request_flag\n")

        try:
            if streaming:
                self._stream_response(
                    effective_model,
                    oai_payload,
                    needs_c_repair,
                    latest_user_text,
                )
            else:
                self._sync_response(
                    effective_model,
                    oai_payload,
                    needs_c_repair,
                    latest_user_text,
                    configured_model,
                    requested_model or effective_model,
                )
        except URLError as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, (TimeoutError, OSError)) and "timed out" in str(reason).lower():
                sys.stderr.write(
                    "[proxy-timeout] kind=connection_or_full_response\n"
                    f"effective_request_timeout={self.ollama_timeout}\n"
                    f"effective_first_token_timeout={self.first_token_timeout}\n"
                    f"exception={exc!r}\n"
                    f"{traceback.format_exc()}\n"
                )
                sys.stderr.write(
                    f"[proxy] request timed out after {self.ollama_timeout}s"
                    f" (model={self.ollama_model}, url={self.ollama_url})"
                    f" — increase CLAW_OLLAMA_TIMEOUT_SECONDS or use a smaller model\n"
                )
                self._send_json_error(
                    504,
                    f"Ollama request timed out after {self.ollama_timeout}s"
                    f" — set CLAW_OLLAMA_TIMEOUT_SECONDS to a higher value",
                )
            else:
                sys.stderr.write(f"[proxy] Ollama 連線失敗：{exc}\n")
                self._send_json_error(502, "無法連線到 Ollama，請先執行 ollama serve")
        except HTTPError as exc:
            sys.stderr.write(f"[proxy] Ollama HTTP 錯誤：{exc}\n")
            self._send_json_error(
                502, f"Ollama 回應 HTTP {exc.code}：{exc.reason or '未知錯誤'}"
            )
        except TimeoutError as exc:
            sys.stderr.write(
                "[proxy-timeout] kind=direct_timeout\n"
                f"effective_request_timeout={self.ollama_timeout}\n"
                f"effective_first_token_timeout={self.first_token_timeout}\n"
                f"exception={exc!r}\n"
                f"{traceback.format_exc()}\n"
            )
            sys.stderr.write(f"[proxy] direct TimeoutError caught: {exc}\n")
            self._send_json_error(
                504, f"Ollama request timed out directly (TimeoutError)"
            )
        except Exception as exc:
            sys.stderr.write(f"[proxy] unknown exception in _handle_messages: {exc}\n{traceback.format_exc()}\n")
            self._send_json_error(500, "Internal proxy error")

    def _sync_response(
        self,
        model: str,
        oai_payload: dict,
        needs_c_repair: bool,
        user_text: str,
        configured_model: str | None = None,
        requested_model: str | None = None,
    ) -> None:
        oai_data = _request_ollama_completion(oai_payload, self.ollama_url, self.ollama_timeout)
        if needs_c_repair:
            oai_data = _repair_c_response(user_text, oai_payload, oai_data, self.ollama_url, self.ollama_timeout)
        result = openai_to_anthropic(oai_data, model)
        result["configured_model"] = configured_model or self.ollama_model
        result["requested_model"] = requested_model or model
        result["effective_model"] = model
        content_text = (result.get("content") or [{}])[0].get("text", "")
        if _DEBUG:
            sys.stderr.write(f"[proxy:debug] final Anthropic response (first 500): {json.dumps(result)[:500]}\n")
        if not content_text:
            sys.stderr.write(f"[proxy] empty model response (model={self.ollama_model})\n")
            self._send_json_error(502, "empty model response")
            return
        body_bytes = json.dumps(result).encode()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body_bytes)))
            self.end_headers()
            self.wfile.write(body_bytes)
        except (BrokenPipeError, ConnectionAbortedError) as exc:
            sys.stderr.write(
                f"[proxy] client disconnected before sync response write completed: {exc}\n"
            )

    def _write_sse_chunk(self, chunk: bytes) -> None:
        self.wfile.write(chunk)
        if _SSE_LOG is not None:
            try:
                _SSE_LOG.write(chunk)
                _SSE_LOG.flush()
            except OSError:
                pass

    def _send_sse_headers(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()

    def _emit_prerendered_text_sse(self, content_text: str, model: str) -> None:
        """Headers 已送出後，把整段文字轉成 Anthropic SSE 並寫出。"""
        try:
            for chunk in text_to_anthropic_sse(content_text, model):
                self._write_sse_chunk(chunk)
                self.wfile.flush()
        except BrokenPipeError:
            sys.stderr.write("[proxy] client disconnected during stream\n")

    def _stream_response(
        self,
        model: str,
        oai_payload: dict,
        needs_c_repair: bool,
        user_text: str,
    ) -> None:
        if needs_c_repair:
            # C 題會走本地檢查 + 重試路徑，需要完整文字才能檢驗。
            # 這條路徑的上游錯誤會直接 bubble 到 _handle_messages 的錯誤包裝器，
            # 因此 header 還沒送之前出錯，仍然可以送 JSON 錯誤。
            oai_data = _request_ollama_completion(oai_payload, self.ollama_url, self.ollama_timeout)
            oai_data = _repair_c_response(
                user_text, oai_payload, oai_data, self.ollama_url, self.ollama_timeout
            )
            content_text = (
                oai_data.get("choices", [{}])[0]
                .get("message", {})
                .get("content", "")
            )
            if _DEBUG:
                sys.stderr.write(f"[proxy:debug] C-repair content (first 200): {content_text[:200]!r}\n")
            self._send_sse_headers()
            self._emit_prerendered_text_sse(content_text, model)
            return

        # 一般路徑：先嘗試打開上游串流，開啟失敗就 bubble 上去；
        # 只有真的拿到上游 stream 才送出 200 header，避免「送完 200 才發現
        # 上游掛掉，outer handler 只好再送一份 502」的協定衝突。
        try:
            # We open with first_token_timeout so the socket timeouts early if the first token is delayed
            upstream = _open_ollama_stream(oai_payload, self.ollama_url, self.first_token_timeout)
        except HTTPError as exc:
            if exc.code != 404:
                raise
            # 舊版 Ollama 沒有 /v1/chat/completions，退回非串流再模擬 SSE。
            oai_data = _request_ollama_completion(oai_payload, self.ollama_url, self.ollama_timeout)
            content_text = (
                oai_data.get("choices", [{}])[0]
                .get("message", {})
                .get("content", "")
            )
            if _DEBUG:
                sys.stderr.write(f"[proxy:debug] fallback content (first 200): {content_text[:200]!r}\n")
            self._send_sse_headers()
            self._emit_prerendered_text_sse(content_text, model)
            return

        # Upstream 就緒，承諾進入串流模式。
        if _DEBUG:
            sys.stderr.write(f"[proxy:debug] opened ollama stream model={self.ollama_model}\n")
        
        # Pull the generator. We want to buffer until we get the first chunk, to handle FirstTokenTimeoutError
        # before sending headers.
        generator = stream_openai_to_anthropic(upstream, model, self.first_token_timeout, self.ollama_timeout, _DEBUG)
        
        try:
            with upstream:
                # To be safe against TimeoutError during the first iteration (which pulls from the stream)
                buffered_chunks = []
                try:
                    for chunk in generator:
                        buffered_chunks.append(chunk)
                        if b"content_block_delta" in chunk:
                            break
                except (FirstTokenTimeoutError, TimeoutError, socket.timeout) as exc:
                    sys.stderr.write(
                        "[proxy-timeout] kind=first_token\n"
                        f"effective_request_timeout={self.ollama_timeout}\n"
                        f"effective_first_token_timeout={self.first_token_timeout}\n"
                        f"exception={exc!r}\n"
                        f"{traceback.format_exc()}\n"
                    )
                    sys.stderr.write(f"[proxy] first-token timeout: {exc}\n")
                    self._send_json_error(502, "model produced no tokens before first-token timeout")
                    return
                
                # First token arrived safely, we can send headers
                self._send_sse_headers()
                for chunk in buffered_chunks:
                    self._write_sse_chunk(chunk)
                self.wfile.flush()

                # Continue the rest of the stream
                for chunk in generator:
                    self._write_sse_chunk(chunk)
                    self.wfile.flush()
        except BrokenPipeError:
            sys.stderr.write("[proxy] client disconnected during stream\n")
        except (
            URLError,
            HTTPError,
            http.client.IncompleteRead,
            http.client.HTTPException,
            ConnectionError,
            OSError,
        ) as exc:
            # Header 已送，再送一份 502 只會打亂 SSE。用 trailer 告訴客戶端
            # 收工，並把錯誤寫到 stderr 給離線 log 追查。
            is_timeout = isinstance(exc, (TimeoutError, OSError)) and "timed out" in str(exc).lower()
            if is_timeout:
                sys.stderr.write(
                    "[proxy-timeout] kind=mid_stream_full_response\n"
                    f"effective_request_timeout={self.ollama_timeout}\n"
                    f"effective_first_token_timeout={self.first_token_timeout}\n"
                    f"exception={exc!r}\n"
                    f"{traceback.format_exc()}\n"
                )
                sys.stderr.write(
                    f"[proxy] mid-stream timeout after {self.ollama_timeout}s"
                    f" (model={self.ollama_model})"
                    f" — increase CLAW_OLLAMA_TIMEOUT_SECONDS\n"
                )
            else:
                sys.stderr.write(f"[proxy] upstream interrupted mid-stream: {exc}\n")
            try:
                self.wfile.write(_mid_stream_error_trailer("上游連線中斷"))
                self.wfile.flush()
            except Exception:
                pass


# ── 設定解析 ──────────────────────────────────────────────────────────────────

def _resolve_model() -> str:
    for var in ("CLAW_MODEL", "OLLAMA_MODEL"):
        val = os.environ.get(var, "").strip()
        if val:
            return val
    return DEFAULT_MODEL


def _normalize_url(raw: str) -> str:
    raw = raw.strip()
    if raw.startswith(("http://", "https://")):
        return raw
    return "http://" + raw


def _resolve_ollama_url() -> str:
    for var in ("CLAW_OLLAMA_URL", "CLAW_OLLAMA_HOST", "OLLAMA_HOST"):
        val = os.environ.get(var, "").strip()
        if val:
            return _normalize_url(val)
    return DEFAULT_OLLAMA_URL


def _default_timeouts_for_model(model: str) -> tuple[int, int]:
    return BENCHMARK_SAFE_MODELS.get(
        model.strip().lower(),
        (DEFAULT_OLLAMA_TIMEOUT, DEFAULT_FIRST_TOKEN_TIMEOUT),
    )


# ── 主程式 ────────────────────────────────────────────────────────────────────

def wait_for_ollama(ollama_url: str, timeout: int = 30) -> bool:
    """等待 Ollama 服務啟動，回傳是否成功。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urlopen(f"{ollama_url}/api/tags", timeout=2):
                return True
        except Exception:
            time.sleep(1)
    return False


def main() -> None:
    parser = argparse.ArgumentParser(description="Anthropic ↔ Ollama 代理")
    parser.add_argument("--model", default=None, help="Ollama 模型名稱")
    parser.add_argument("--ollama-model", default=None, help="實際送給 Ollama 的模型名稱")
    parser.add_argument("--port", type=int, default=None, help="代理監聽埠")
    parser.add_argument("--ollama-url", default=None, help="Ollama 服務 URL")
    parser.add_argument(
        "--system-prompt",
        default=None,
        help="附加到每次請求的預設 system prompt",
    )
    parser.add_argument("--prompt-profile", default=None, help="local_ai/prompts 底下的 prompt profile")
    parser.add_argument("--prompt-dir", default=None, help="prompt profile 目錄")
    parser.add_argument("--first-token-timeout", type=int, default=None, help="First token timeout in seconds")
    parser.add_argument("--smoke-test", action="store_true", help="Enable smoke test mode")
    args = parser.parse_args()

    model = args.model or _resolve_model()
    ollama_url = _normalize_url(args.ollama_url) if args.ollama_url else _resolve_ollama_url()
    port = args.port if args.port is not None else int(os.environ.get("CLAW_PROXY_PORT", str(DEFAULT_PORT)))
    ollama_model = args.ollama_model or model
    default_ollama_timeout, default_first_token_timeout = _default_timeouts_for_model(model)
    try:
        ollama_timeout = int(
            os.environ.get("CLAW_OLLAMA_TIMEOUT_SECONDS", str(default_ollama_timeout))
        )
    except ValueError:
        ollama_timeout = default_ollama_timeout
        
    try:
        first_token_timeout = args.first_token_timeout or int(
            os.environ.get(
                "CLAW_FIRST_TOKEN_TIMEOUT_SECONDS",
                str(default_first_token_timeout),
            )
        )
    except ValueError:
        first_token_timeout = default_first_token_timeout

    ProxyHandler.ollama_url = ollama_url
    ProxyHandler.local_model = model
    ProxyHandler.ollama_model = ollama_model
    ProxyHandler.ollama_timeout = ollama_timeout
    ProxyHandler.first_token_timeout = first_token_timeout
    ProxyHandler.smoke_test = args.smoke_test
    ProxyHandler.default_system_prompt = load_prompt_profile(
        profile=args.prompt_profile,
        prompt_dir=args.prompt_dir,
        override_prompt=args.system_prompt,
    )

    sys.stderr.write(f"[proxy] Ollama URL: {ollama_url}\n")
    sys.stderr.write(f"[proxy] model: {model}\n")
    
    size_class = "large"
    if re.search(r":(0\.5|1|1\.5|3)b", model, re.I): size_class = "small"
    elif re.search(r":(7|8)b", model, re.I): size_class = "medium"
    
    sys.stderr.write(f"[proxy] model size class: {size_class}\n")
    sys.stderr.write(f"[proxy] port: {port}\n")
    sys.stderr.write(f"[proxy] full timeout: {ollama_timeout}s\n")
    sys.stderr.write(f"[proxy] first-token timeout: {first_token_timeout}s\n")
    sys.stderr.write(f"[proxy] retry count: {_max_repair_retries()}\n")
    sys.stderr.write(f"[proxy] force non-stream: {str(os.environ.get('CLAW_FORCE_NON_STREAM', '') == '1').lower()}\n")
    if _DEBUG:
        sys.stderr.write("[proxy] debug: CLAW_DEBUG enabled\n")
        _open_sse_log()
    sys.stderr.write(f"[proxy] 等待 Ollama 啟動...\n")
    if not wait_for_ollama(ollama_url):
        sys.stderr.write("[proxy] 錯誤：無法連線到 Ollama，請先執行 ollama serve\n")
        sys.exit(1)

    server = HTTPServer(("127.0.0.1", port), ProxyHandler)
    sys.stderr.write(
        f"[proxy] 就緒 ─ 監聽 localhost:{port}  →  Ollama({model})\n"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        sys.stderr.write("\n[proxy] 關閉\n")


if __name__ == "__main__":
    main()
