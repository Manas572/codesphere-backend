import json
import logging
import os
import shlex
import signal
import subprocess
import sys

logger = logging.getLogger(__name__)

TRACER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tracer.py")

PYTHON_BIN = os.environ.get("VISUALIZER_PYTHON", sys.executable)
WRAPPER = shlex.split(os.environ.get("VISUALIZER_COMMAND", ""))

MAX_CODE_CHARS = 20_000
MAX_INPUT_CHARS = 20_000
HARD_TIMEOUT = 8         
MAX_RESULT_BYTES = 20 * 1024 * 1024


def _result(status, message, error=None):
    return {"status": status, "message": message, "error": error, "stdout": "", "steps": []}


def run_and_trace(code, user_input="", limits=None):
    if not isinstance(code, str) or not code.strip():
        return _result("rejected", "No code to run.")
    if len(code) > MAX_CODE_CHARS:
        return _result("rejected", f"Code is longer than {MAX_CODE_CHARS} characters.")
    user_input = user_input or ""
    if len(user_input) > MAX_INPUT_CHARS:
        return _result("rejected", f"Input is longer than {MAX_INPUT_CHARS} characters.")

    payload = json.dumps({"code": code, "input": user_input, "limits": limits or {}}).encode("utf-8")
    cmd = WRAPPER + [PYTHON_BIN, "-I", "-S", TRACER_PATH]
    try:
        proc = subprocess.run(
            cmd, input=payload, capture_output=True, timeout=HARD_TIMEOUT,
            env={}, cwd="/", start_new_session=True,
        )
    except subprocess.TimeoutExpired:
        return _result("timeout", "Program ran too long without reaching a traceable step "
                                  "(e.g. a single huge computation).")
    except OSError:
        logger.exception("Could not start visualizer tracer")
        return _result("internal_error", "Visualizer is unavailable right now.")

    if proc.returncode in (-signal.SIGXCPU, -signal.SIGKILL):
        return _result("timeout", "Program used too much CPU time.")
    if len(proc.stdout) > MAX_RESULT_BYTES:
        return _result("trace_too_large", "Trace is too large to send.")
    try:
        result = json.loads(proc.stdout.decode("utf-8"))
    except ValueError:
        logger.error("Tracer failed (rc=%s): %s", proc.returncode,
                     proc.stderr.decode("utf-8", "replace")[-2000:])
        return _result("internal_error", "Visualizer failed to run this program.")
    return result