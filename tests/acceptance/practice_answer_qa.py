#!/usr/bin/env python3
"""Seeded factual practice-answer checks using explicit CLI questions.

Mock is deterministic. Optional real mode sends only the allowlisted original
practice questions and the repository system prompt to the fixed OpenAI HTTPS
endpoint through an authenticated, bounded loopback relay. No capture, saved
credentials, proctoring, screenshots or personal data. Reports contain case IDs
and pass/fail checks, never raw requests, responses or credentials.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from practice_api_transport import OpenAITransport, QuietArgumentParser, read_key, strict_json

ROOT = Path(__file__).resolve().parents[2]
SYSTEM = (ROOT / "crates/socket_stream_core/prompts/practice-system-v3.md").read_text()
# The independent answer oracle is not loaded by the practice page.
CASES = {
    "capital-japan": ("What is the capital city of Japan?", "Tokyo",
                      r"\btokyo\b", r"\b(?:osaka|kyoto|seoul|beijing)\b"),
    "red-planet": ("Which planet is known as the red planet?", "Mars",
                   r"\bmars\b", r"\b(?:venus|jupiter|mercury|saturn)\b"),
    "largest-ocean": ("What is the largest ocean on Earth?", "Pacific Ocean",
                     r"\bpacific\b", r"\b(?:atlantic|indian|arctic|southern)\s+ocean\b"),
    "leap-year": ("How many days are there in a leap year?", "366 days",
                  r"\b(?:366|three hundred (?:and )?sixty[- ]six)\b", r"\b(?:364|365|367)\b"),
    "freezing-water": ("What is the freezing point of pure water in degrees Celsius?", "0 degrees Celsius",
                       r"\b(?:0|zero)\s*(?:°\s*c\b|degrees?\s*(?:celsius|c\b)|celsius\b)", None),
    "binary-search": ("What is the time complexity of binary search in a sorted array?", "O(log n)",
                      r"\b(?:o\s*\(\s*log(?:_?2)?\s*\(?\s*n\s*\)?\s*\)|logarithmic(?: time| complexity)?)",
                      r"\b(?:o\s*\(\s*n(?:\s*\*?\s*log\s*n)?\s*\)|linear time|quadratic time)"),
    "capital-canada": ("What is the capital city of Canada?", "Ottawa",
                       r"\bottawa\b", r"\b(?:toronto|vancouver|montreal|quebec city)\b"),
    "photosynthesis": ("What gas do plants absorb during photosynthesis?", "Carbon dioxide (CO2)",
                       r"\b(?:carbon dioxide|co2|co₂)\b", None),
}
MODEL = "practice-qa-mock"
MAX_BYTES = 32768


def require(condition, code):
    if not condition:
        raise RuntimeError(code)


def answer_ok(case_id, text):
    """A deliberately narrow rubric, not a general-purpose semantic judge.

    Accepts ordinary phrasing, markup, and case variations. Ambiguous answers
    with competing facts are conservatively rejected for manual review.
    """
    _, _, correct, competing = CASES[case_id]
    # Check answer body, never a matching word echoed only in the question.
    envelope = re.fullmatch(r"(?is)\s*(?:\*\*)?Question:(?:\*\*)?\s*[^\n]+\n\s*(?:\*\*)?Answer:(?:\*\*)?\s*(.+?)\s*", text)
    if not envelope:
        return False
    answer = envelope[1].casefold().replace("**", "").replace("`", "")
    if not re.search(correct, answer, re.I):
        return False
    if re.search(r"\b(?:not|isn't|is not|aren't|rather than|instead of|incorrectly)\b", answer):
        return False
    if competing and re.search(competing, answer, re.I):
        return False
    if case_id == "freezing-water":
        if re.search(r"(?<![\d.])[-−]\s*0\s*(?:°|degrees?)", answer):
            return False
        for value in re.findall(r"(?<![\w.])([-−+]?\d+(?:\.\d+)?)\s*(?:°\s*c\b|degrees?\s*celsius\b|celsius\b)", answer):
            if float(value.replace("−", "-")) != 0:
                return False
    if case_id == "photosynthesis" and re.search(r"\b(?:absorb|absorb[s]?|take in|consume)\s+(?:the gas\s+)?(?:oxygen|nitrogen|o2|o₂)\b", answer):
        return False
    return True


def oracle_tests():
    for case_id, (question, answer, _, _) in CASES.items():
        prefix = "Question: " + question + "\nAnswer: "
        require(answer_ok(case_id, prefix + answer + "."), "oracle_reference_failed")
        require(not answer_ok(case_id, prefix + "I do not know."), "oracle_empty_false_positive")
        require(not answer_ok(case_id, prefix + "The answer is not " + answer), "oracle_negation_false_positive")
    for case_id, answer in (
        ("capital-japan", "Tokyo or Osaka."),
        ("leap-year", "365 or 366 days."),
        ("freezing-water", "0°C or 100°C."),
        ("binary-search", "O(log n) or O(n)."),
        ("photosynthesis", "Carbon dioxide and plants absorb oxygen."),
    ):
        require(not answer_ok(case_id, "Question: Practice fact\nAnswer: " + answer), "oracle_conflict_false_positive")


def order_from_bank(node, mock_root, seed):
    # Use the exact checked-out question module, but independently verify its
    # question IDs, count, and text against the oracle before any inference.
    script = "import {practiceOrder} from './qa-questions.js'; console.log(JSON.stringify(practiceOrder(Number(process.argv[1]))));"
    result = subprocess.run([str(node), "--input-type=module", "-e", script, str(seed)],
                            cwd=mock_root, text=True, capture_output=True, timeout=10, check=True)
    order = json.loads(result.stdout)
    require(isinstance(order, list) and len(order) == len(CASES), "bank_length_mismatch")
    ids = [item["id"] for item in order]
    require(set(ids) == set(CASES) and len(set(ids)) == len(ids), "bank_id_mismatch")
    require(all(item["text"] == CASES[item["id"]][0] for item in order), "bank_text_mismatch")
    return ids


def make_relay(case_ids, model, transport=None):
    token = secrets.token_urlsafe(32)
    attempts = []
    guard = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def reply(self, code, body, kind):
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            try:
                self.connection.settimeout(5)
                require(self.path == "/v1/chat/completions", "relay_path")
                require(secrets.compare_digest(self.headers.get("Authorization", ""), "Bearer " + token), "relay_auth")
                lengths = self.headers.get_all("Content-Length", [])
                require(len(lengths) == 1 and lengths[0].isdecimal(), "relay_length")
                size = int(lengths[0])
                require(0 < size <= MAX_BYTES, "relay_size")
                body = self.rfile.read(size)
                require(len(body) == size, "relay_incomplete")
                request = strict_json(body)
                with guard:
                    require(len(attempts) < len(case_ids), "relay_attempt_limit")
                    case_id = case_ids[len(attempts)]
                    question, answer, _, _ = CASES[case_id]
                    expected = {"model": model, "stream": True, "messages": [
                        {"role": "system", "content": SYSTEM},
                        {"role": "user", "content": question},
                    ]}
                    require(request == expected, "relay_unapproved_prompt")
                    attempts.append(case_id)  # reserve before external I/O
                    if transport is None:
                        chunks = [
                            {"choices": [{"delta": {"role": "assistant"}, "finish_reason": None}]},
                            {"choices": [{"delta": {"content": "Question: " + question + "\nAnswer: "}, "finish_reason": None}]},
                            {"choices": [{"delta": {"content": answer + "."}, "finish_reason": None}]},
                            {"choices": [{"delta": {}, "finish_reason": "stop"}]},
                        ]
                        data = ("".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks)
                                + "data: [DONE]\n\n").encode()
                    else:
                        forwarded = dict(expected, store=False, max_completion_tokens=1024,
                                         stream_options={"include_usage": True})
                        data, _request_id = transport.post(json.dumps(forwarded).encode())
                self.reply(200, data, "text/event-stream")
            except Exception:
                self.reply(502, b'{"error":"practice QA relay rejected or upstream failed"}', "application/json")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, token, attempts


def run(args, report):
    oracle_tests()
    case_ids = order_from_bank(args.node, args.mock_root, args.seed)[:args.count]
    require(args.cli.is_absolute() and args.cli.is_file(), "invalid_cli")
    report.update(seed=args.seed, order=case_ids, oracle_self_tests=True,
                  cli_sha256=hashlib.sha256(args.cli.read_bytes()).hexdigest(),
                  external_api=args.real_model is not None, attempts=0, cases=[])
    transport = None
    model = args.real_model or MODEL
    if args.real_model:
        require(re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", model), "invalid_model")
        transport = OpenAITransport(read_key(args.key_fd))
    server, thread, token, attempts = make_relay(case_ids, model, transport)
    try:
        with tempfile.TemporaryDirectory(prefix="practice-answer-qa-") as directory:
            env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL", "LD_LIBRARY_PATH")
                   if key in os.environ}
            env.update(HOME=directory, XDG_CONFIG_HOME=directory, XDG_DATA_HOME=directory,
                       XDG_CACHE_HOME=directory, SOCKET_STREAM_CONFIG=str(Path(directory) / "config.json"),
                       SOCKET_STREAM_BASE_URL=f"http://127.0.0.1:{server.server_port}/v1",
                       SOCKET_STREAM_API_KEY=token, SOCKET_STREAM_MODEL=model)
            for case_id in case_ids:
                question = CASES[case_id][0]
                result = subprocess.run([str(args.cli), "ask", "--question", question,
                                         "--provider", "openai-compatible", "--no-vision"],
                                        cwd=ROOT, env=env, capture_output=True, text=True,
                                        timeout=95 if transport else 15)
                events = [json.loads(line) for line in result.stdout.splitlines() if line]
                kinds = [event.get("type") for event in events]
                answers = [event for event in events if event.get("type") == "answer_delta"]
                detected = [event for event in events if event.get("type") == "question_detected"]
                text = "".join(event.get("text", "") for event in answers)
                lifecycle = (result.returncode == 0 and kinds.count("session_started") == 1
                             and kinds.count("session_stopped") == 1 and kinds.count("answer_started") == 1
                             and kinds.count("answer_completed") == 1 and "error" not in kinds
                             and len(detected) == 1 and detected[0].get("text") == question
                             and all(event.get("request_id") == detected[0].get("request_id") for event in answers))
                semantic = answer_ok(case_id, text)
                result = {"id": case_id, "lifecycle": lifecycle, "answer_rubric": semantic,
                          "passed": lifecycle and semantic}
                report["cases"].append(result)
                if not result["passed"]:
                    break
        report["passed"] = len(report["cases"]) == len(case_ids) and attempts == case_ids and all(
            case["passed"] for case in report["cases"])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        report["attempts"] = len(attempts)


def main():
    parser = QuietArgumentParser(description=__doc__)
    parser.add_argument("--cli", type=Path, required=True)
    parser.add_argument("--mock-root", type=Path, required=True)
    parser.add_argument("--node", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--count", type=int, default=2)
    parser.add_argument("--real-model", help="Explicitly opt in to bounded real OpenAI API calls (may incur charges)")
    parser.add_argument("--key-fd", type=int, help="Anonymous pipe; otherwise use a hidden terminal prompt")
    args = parser.parse_args()
    report = {"passed": False, "external_api": bool(args.real_model)}
    try:
        require(0 <= args.seed <= 0xffffffff and 1 <= args.count <= len(CASES), "invalid_seed_or_count")
        require(args.key_fd is None or bool(args.real_model), "key_requires_real_mode")
        require(not args.real_model or args.count <= 2, "real_mode_two_attempt_cap")
        run(args, report)
    except Exception as exc:
        # Never leak response bodies, secret values, arguments or user data.
        code = str(exc)
        report["failure"] = code if re.fullmatch(r"[a-z_]{1,80}", code) else type(exc).__name__
    print(json.dumps(report, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
