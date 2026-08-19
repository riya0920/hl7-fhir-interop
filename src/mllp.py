"""MLLP: the actual transport, over real TCP sockets.

The spec says implement it, do not skip to HTTP, and it is right to insist.
MLLP is Minimal Lower Layer Protocol and it is genuinely minimal:

    <0x0B> message-content <0x1C><0x0D>

That is the entire framing. It matters because it is a STREAM protocol, and the
consequences are the things that actually break integration engines:

  * a single TCP read can return half a message, or two messages, or one and a
    half. Anything that assumes one recv() equals one message works in testing
    and fails under load, which is the worst possible failure schedule.
  * there is no length prefix, so the end block is the only way to know a
    message finished. A sender that dies mid-message leaves a partial frame in
    the buffer forever unless there is a timeout.
  * acknowledgement is synchronous and in-band: the sender blocks until it gets
    an ACK back over the same connection, so a slow consumer becomes
    backpressure on the sending system -- which in a hospital is the EHR.

`MllpFramer` is therefore a byte-buffer state machine rather than a read loop,
and `test_framer_handles_split_and_coalesced_reads` feeds it deliberately
awkward chunk boundaries.
"""

from __future__ import annotations

import socket
import threading

START_BLOCK = 0x0B
END_BLOCK = 0x1C
CARRIAGE_RETURN = 0x0D


class MllpFramer:
    """Incremental framer. Feed it arbitrary byte chunks, get whole messages."""

    def __init__(self, max_message_bytes=1_048_576):
        self._buf = bytearray()
        self.max_message_bytes = max_message_bytes
        self.discarded_leading_bytes = 0

    def feed(self, chunk):
        """Return a list of complete message bodies (bytes, framing stripped)."""
        self._buf.extend(chunk)
        out = []
        while True:
            start = self._buf.find(bytes([START_BLOCK]))
            if start == -1:
                # No start block at all: everything buffered is junk between
                # messages. Dropping it is deliberate -- keeping it would let a
                # sender that never sends a start block exhaust memory.
                if self._buf:
                    self.discarded_leading_bytes += len(self._buf)
                    self._buf.clear()
                return out
            if start > 0:
                self.discarded_leading_bytes += start
                del self._buf[:start]
            end = self._buf.find(bytes([END_BLOCK, CARRIAGE_RETURN]))
            if end == -1:
                if len(self._buf) > self.max_message_bytes:
                    raise ValueError(
                        f"message exceeded {self.max_message_bytes} bytes with "
                        f"no end block; dropping connection")
                return out                      # wait for more bytes
            out.append(bytes(self._buf[1:end]))
            del self._buf[:end + 2]

    @property
    def pending_bytes(self):
        return len(self._buf)


def wrap(payload):
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    return bytes([START_BLOCK]) + payload + bytes([END_BLOCK, CARRIAGE_RETURN])


class MllpServer:
    """Threaded MLLP listener. `handler(bytes) -> str` returns the ACK body."""

    def __init__(self, handler, host="127.0.0.1", port=0):
        self.handler = handler
        self.host = host
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((host, port))
        self._sock.listen(8)
        self.port = self._sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = None
        self.messages_received = 0

    def start(self):
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        return self

    def _serve(self):
        self._sock.settimeout(0.25)
        while not self._stop.is_set():
            try:
                conn, _addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,),
                             daemon=True).start()

    def _handle_conn(self, conn):
        framer = MllpFramer()
        conn.settimeout(2.0)
        try:
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(4096)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                for payload in framer.feed(chunk):
                    self.messages_received += 1
                    ack = self.handler(payload)
                    conn.sendall(wrap(ack))
        except OSError:
            pass
        finally:
            conn.close()

    def stop(self):
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        if self._thread:
            self._thread.join(timeout=2)


class MllpClient:
    """Synchronous sender. Blocks for the ACK, as a real interface engine does."""

    def __init__(self, host="127.0.0.1", port=2575, timeout=5.0):
        self.host, self.port, self.timeout = host, port, timeout
        self._sock = None

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc):
        self.close()

    def connect(self):
        self._sock = socket.create_connection((self.host, self.port),
                                              timeout=self.timeout)
        self._framer = MllpFramer()
        return self

    def send(self, message):
        self._sock.sendall(wrap(message))
        while True:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("connection closed before ACK")
            acks = self._framer.feed(chunk)
            if acks:
                return acks[0].decode("utf-8", "replace")

    def close(self):
        if self._sock:
            self._sock.close()
            self._sock = None
