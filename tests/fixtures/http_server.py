"""A real ephemeral HTTP server for isolated consumer contract checks."""

import socket
from contextlib import contextmanager
from threading import Thread
from time import monotonic, sleep

import uvicorn


@contextmanager
def toolbox_server(app):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 10
            while not server.started and thread.is_alive() and monotonic() < deadline:
                sleep(0.01)
            assert server.started, "Toolbox HTTP server did not start"
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(10)
            assert not thread.is_alive(), "Toolbox HTTP server did not stop"
