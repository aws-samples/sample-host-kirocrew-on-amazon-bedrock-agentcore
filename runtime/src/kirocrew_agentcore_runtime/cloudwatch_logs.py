"""Direct CloudWatch Logs shipping for the runtime's own records.

The AgentCore platform's stdout pipeline has repeatedly stopped delivering
container output (both runtime log groups went silent mid-incident), which
left production failures undiagnosable. The runtime therefore ships its own
records to the deployment's dedicated log group over the AWS API. Shipping
is strictly best-effort: a logging failure must never break the sandbox.
"""

from __future__ import annotations

import atexit
import logging
import threading
import uuid
from typing import Any

from kirocrew_agentcore_runtime.snapshot import RestoreDetector, reseed

_BATCH_LIMIT = 100
_FLUSH_SECONDS = 5.0
# Records held while shipping is failing or slow; older ones are dropped.
_BUFFER_LIMIT = 10_000
# PutLogEvents caps a single event at 256 KiB; stay far below it.
_MESSAGE_LIMIT = 8_000


class CloudWatchLogHandler(logging.Handler):
    """Buffer log records and ship them to CloudWatch in batches.

    A daemon thread flushes every ``_FLUSH_SECONDS`` or ``_BATCH_LIMIT``
    records. Every AWS interaction is wrapped: the handler degrades to
    dropping records rather than raising into application code.
    """

    def __init__(
        self,
        client: Any,
        group: str,
        stream: str | None = None,
        restore_detector: RestoreDetector | None = None,
    ) -> None:
        super().__init__()
        self._client = client
        self._group = group
        # A generated name is chosen before a Runtime V2 snapshot, so every
        # restored microVM would write to the same stream; it is re-drawn on
        # restore. An explicit name is the caller's to keep.
        self._generated = stream is None
        self._restores = restore_detector or RestoreDetector()
        self._stream = stream or _new_stream_name()
        self._buffer: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._stream_ready = False
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._pump, name="cw-log-shipper", daemon=True)
        self._thread.start()
        atexit.register(self.flush)

    @property
    def stream_name(self) -> str:
        return self._stream

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record)[:_MESSAGE_LIMIT]
        except Exception:
            return
        event = {"timestamp": int(record.created * 1000), "message": message}
        with self._lock:
            self._buffer.append(event)
            if len(self._buffer) > _BUFFER_LIMIT:
                # Shipping is stuck: keep the newest records, bounded.
                del self._buffer[: len(self._buffer) - _BUFFER_LIMIT]
            full = len(self._buffer) >= _BATCH_LIMIT
        if full:
            # Never ship from the caller's thread: emit runs on the event
            # loop, and a PutLogEvents call that hangs on a dead connection
            # would freeze every request until the SDK times out.
            self._wake.set()

    def flush(self) -> None:
        with self._lock:
            if not self._buffer:
                return
            batch, self._buffer = self._buffer[:_BATCH_LIMIT], self._buffer[_BATCH_LIMIT:]
        try:
            if self._restores.restored():
                # This flush is usually the first TLS connection after a restore.
                reseed()
                if self._generated:
                    self._stream = _new_stream_name()
                    self._stream_ready = False
            if not self._stream_ready:
                try:
                    self._client.create_log_stream(
                        logGroupName=self._group, logStreamName=self._stream
                    )
                except self._client.exceptions.ResourceAlreadyExistsException:
                    pass
                self._stream_ready = True
            # PutLogEvents requires chronological order within a batch.
            batch.sort(key=lambda event: event["timestamp"])
            self._client.put_log_events(
                logGroupName=self._group,
                logStreamName=self._stream,
                logEvents=batch,
            )
        except Exception:
            # Drop the batch: growing the buffer during an outage would
            # trade a lost log line for a memory leak.
            return

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        self.flush()
        super().close()

    def _pump(self) -> None:
        while True:
            self._wake.wait(_FLUSH_SECONDS)
            self._wake.clear()
            if self._stop.is_set():
                return
            self.flush()
            with self._lock:
                backlog = len(self._buffer) >= _BATCH_LIMIT
            if backlog:
                self._wake.set()


def _new_stream_name() -> str:
    # uuid4 reads os.urandom on each call, so a draw after a restore is fresh.
    return f"runtime-{uuid.uuid4()}"
