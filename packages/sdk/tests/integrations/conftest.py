"""Local-only guard for framework fixtures."""

import socket
from threading import local

import pytest


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    attempts = []
    state = local()
    connect = socket.socket.connect
    socketpair = socket.socketpair

    def deny(*args, **kwargs):
        attempts.append(None)
        pytest.fail("An offline callback fixture attempted network access")

    def paired_socket(*args, **kwargs):
        # Older Windows Python uses loopback for the event loop's wakeup pipe.
        state.creating_pair = True
        try:
            return socketpair(*args, **kwargs)
        finally:
            state.creating_pair = False

    def connect_only_for_pair(sock, address):
        if getattr(state, "creating_pair", False):
            return connect(sock, address)
        deny()

    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "false")
    monkeypatch.setattr(socket, "getaddrinfo", deny)
    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(socket, "socketpair", paired_socket)
    monkeypatch.setattr(socket.socket, "connect", connect_only_for_pair)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    yield
    assert not attempts, "An offline callback fixture attempted network access"
