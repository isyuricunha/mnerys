"""Import the native app with fixture-only loopback transport, never live Telegram."""
from http.client import HTTPConnection
import ipaddress
import os
import socket


_FIXTURE_PORT = int(os.environ["MNERYS_CROSS_CLIENT_FIXTURE_PORT"])
if not 1 <= _FIXTURE_PORT <= 65535:
    raise ValueError("Cross-client acceptance requires an isolated fixture port")


def _loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _guard_connect(method):
    def connect(sock, address):
        if isinstance(address, tuple) and not _loopback(address[0]):
            raise OSError("Cross-client acceptance uses only loopback TCP")
        return method(sock, address)
    return connect


_base_getaddrinfo = socket.getaddrinfo


def _resolve(host, *args, **kwargs):
    if host is not None and not _loopback(host):
        raise OSError("Cross-client acceptance does not resolve external addresses")
    return _base_getaddrinfo(host, *args, **kwargs)


socket.socket.connect = _guard_connect(socket.socket.connect)
socket.socket.connect_ex = _guard_connect(socket.socket.connect_ex)
socket.getaddrinfo = _resolve

from src import telegram_bot_api  # noqa: E402


def _local_bot_api(path, body, *, timeout):
    connection = HTTPConnection("127.0.0.1", _FIXTURE_PORT, timeout=timeout)
    try:
        connection.request("POST", "/bot-api/" + path.rsplit("/", 1)[1], body)
        response = connection.getresponse()
        return response.status, response.read(131_072)
    finally:
        connection.close()


def _local_file_download(path, limit):
    expected_prefix = "/file/bot"
    if not path.startswith(expected_prefix) or not path.endswith("/documents/input.txt"):
        raise ValueError("Unexpected fixture file route")
    connection = HTTPConnection("127.0.0.1", _FIXTURE_PORT, timeout=3)
    try:
        connection.request("GET", "/fixture-file/documents/input.txt")
        response = connection.getresponse()
        return response.status, response.read(limit + 1)
    finally:
        connection.close()


telegram_bot_api._send_https = _local_bot_api
telegram_bot_api._download_https = _local_file_download

from app import app  # noqa: E402,F401
