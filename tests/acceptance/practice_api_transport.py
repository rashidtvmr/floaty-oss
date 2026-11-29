"""Bounded HTTPS transport for explicitly authorized independent practice QA.

Derived from the existing synthetic provider smoke-test helper. The test
reads credentials only through the existing explicit interactive input or
anonymous-pipe interface. It never loads saved profiles automatically.
"""
import argparse
import getpass
import http.client
import json
import os
import re
import socket
import ssl
import stat
import sys
import warnings

UPSTREAM_HOST = "api.openai.com"
UPSTREAM_PATH = "/v1/chat/completions"
MAX_RESPONSE_BYTES = 2_097_152

class SmokeFailure(Exception):
    """Only fixed, non-sensitive failure codes may leave the harness."""


class QuietArgumentParser(argparse.ArgumentParser):
    def error(self, _message):
        # Do not echo an accidental credential supplied as an unknown argument.
        print(json.dumps({"schema": 1, "success": False, "failure_code": "invalid_arguments"}))
        raise SystemExit(2)


def require(condition, code):
    if not condition:
        raise SmokeFailure(code)


def strict_json(value):
    def pairs(items):
        result = {}
        for key, item in items:
            require(key not in result, "duplicate_json_key")
            result[key] = item
        return result

    def constant(_value):
        raise SmokeFailure("nonstandard_json_constant")

    return json.loads(value, object_pairs_hook=pairs, parse_constant=constant)


def transport_failure_code(phase, error):
    categories = (
        (socket.gaierror, "dns"),
        (ssl.SSLCertVerificationError, "tls_certificate"),
        (ssl.SSLError, "tls"),
        (TimeoutError, "timeout"),
        (ConnectionError, "connection"),
        (http.client.HTTPException, "http_protocol"),
        (OSError, "os_error"),
    )
    category = next((name for kind, name in categories if isinstance(error, kind)), "error")
    return "upstream_" + phase + "_" + category


class OpenAITransport:
    """Fixed HTTPS destination, with an optional explicitly selected CONNECT proxy."""
    def __init__(self, key, proxy=None):
        self._key = key
        self._proxy = proxy

    def post(self, body):
        connection = None
        phase = "tls_setup"
        try:
            # Unlike create_default_context(), this does not opt in to the
            # SSLKEYLOGFILE environment variable's persistent TLS key logging.
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_default_certs()
            host, port = self._proxy or (UPSTREAM_HOST, 443)
            connection = http.client.HTTPSConnection(host, port, timeout=75, context=context)
            if self._proxy is not None:
                # No credentials enter CONNECT. HTTPSConnection validates the
                # tunneled OpenAI hostname before sending the API request.
                connection.set_tunnel(UPSTREAM_HOST, 443)
            phase = "connect"
            connection.connect()
            phase = "send_request"
            connection.request("POST", UPSTREAM_PATH, body=body, headers={
                "Authorization": "Bearer " + self._key,
                "Content-Type": "application/json", "Accept": "text/event-stream",
            })
            phase = "read_response"
            response = connection.getresponse()
            status = response.status
            require(status == 200, "upstream_http_" + str(status))
            require(response.getheader("Content-Type", "").startswith("text/event-stream"),
                    "upstream_not_sse")
            phase = "read_body"
            data = response.read(MAX_RESPONSE_BYTES + 1)
            require(len(data) <= MAX_RESPONSE_BYTES, "upstream_response_too_large")
            request_id = response.getheader("x-request-id", "")
            if not re.fullmatch(r"req_[A-Za-z0-9_-]{1,120}", request_id):
                request_id = None
            return data, request_id
        except SmokeFailure:
            raise
        except Exception as error:
            raise SmokeFailure(transport_failure_code(phase, error)) from None
        finally:
            if connection is not None:
                connection.close()


def read_key(fd):
    if fd is not None:
        require(sys.platform.startswith("linux"), "credential_fd_verification_requires_linux")
        require(fd not in (1, 2), "credential_fd_not_input")
        mode = os.fstat(fd).st_mode
        require(stat.S_ISFIFO(mode), "credential_fd_must_be_anonymous_pipe")
        require(os.readlink(f"/proc/self/fd/{fd}").startswith("pipe:["),
                "credential_fd_must_be_anonymous_pipe")
        data = bytearray()
        try:
            while b"\n" not in data:
                chunk = os.read(fd, min(1024, 8193 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                require(len(data) <= 8192, "credential_input_invalid")
            key = data.decode("ascii").strip()
        finally:
            data[:] = b"\0" * len(data)
            os.close(fd)
    else:
        # Refuse getpass's non-TTY echo fallback instead of exposing input.
        try:
            with open("/dev/tty", "w") as terminal, warnings.catch_warnings():
                require(terminal.isatty(), "hidden_terminal_unavailable")
                warnings.simplefilter("error", getpass.GetPassWarning)
                key = getpass.getpass("OpenAI API key (hidden): ", stream=terminal).strip()
        except (OSError, getpass.GetPassWarning):
            raise SmokeFailure("hidden_terminal_unavailable_use_anonymous_fd") from None
    require(key and len(key) <= 8192 and all(33 <= ord(char) <= 126 for char in key),
            "credential_input_invalid")
    return key
