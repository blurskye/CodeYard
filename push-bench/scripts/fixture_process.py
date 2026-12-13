"""Bounded child output for fixture commands; callers report operations, not credentials."""

from contextlib import ExitStack
import os
import selectors
import signal
import subprocess
import tempfile
import threading
import time


# Do not echo child argv, raw HTTP bodies, or Git's packet stream. Remote output is
# untrusted, and setup and Git both handle credentials.
def command(args, *, env=None, timeout=40, input=None, combine_stderr=True):
    deadline = time.monotonic() + timeout
    with ExitStack() as stack:
        stdin = subprocess.DEVNULL
        if input is not None:
            stdin = stack.enter_context(tempfile.TemporaryFile())
            stdin.write(input)
            stdin.seek(0)
        # An interrupt during Popen must not leave a child whose session ID
        # never reached the caller (in particular, an in-flight CREATE).
        pending = []
        previous = {}
        child = None
        try:
            try:
                if threading.current_thread() is threading.main_thread():
                    def defer(signum, frame):
                        if not pending:
                            pending.append((signum, frame))

                    for sig in (signal.SIGINT, signal.SIGTERM):
                        handler = signal.getsignal(sig)
                        if callable(handler):
                            previous[sig] = signal.signal(sig, defer)
                child = stack.enter_context(subprocess.Popen(
                    args, env=env, stdin=stdin, stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT if combine_stderr else subprocess.DEVNULL,
                    start_new_session=True,
                ))
            finally:
                for sig, handler in previous.items():
                    signal.signal(sig, handler)
            if pending:
                sig, frame = pending[0]
                previous[sig](sig, frame)
            tail = bytearray()
            with selectors.DefaultSelector() as output:
                output.register(child.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not output.select(remaining):
                        raise subprocess.TimeoutExpired(args, timeout)
                    chunk = os.read(child.stdout.fileno(), 8192)
                    if not chunk:
                        break
                    tail.extend(chunk)
                    del tail[:-65536]
            return child.wait(timeout=max(0, deadline - time.monotonic())), tail.decode(errors="replace")
        except BaseException as error:
            if child is not None:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if isinstance(error, subprocess.TimeoutExpired):
                return None, "timeout"
            raise
