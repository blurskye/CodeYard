"""Bounded capture for fixture-owned POSIX client processes."""
import contextlib
import os
import selectors
import signal
import subprocess
import time

MIB = 1024 * 1024


class OutputLimit(subprocess.SubprocessError):
    pass


def kill_group(process):
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)


def spawn(argv, *, input=None, cwd=None, env=None):
    return subprocess.Popen(list(map(str, argv)), cwd=cwd, env=env, start_new_session=True,
                            stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def collect(process, *, timeout, input=None, stdout_limit=4 * MIB, stderr_limit=MIB,
            text=True, on_output=None):
    """Drain both pipes (and feed stdin) without an unbounded communicate buffer."""
    deadline = time.monotonic() + timeout
    buffers = {"stdout": bytearray(), "stderr": bytearray()}
    limits = {"stdout": stdout_limit, "stderr": stderr_limit}
    if isinstance(input, str):
        input = input.encode()
    remaining = memoryview(input if input is not None else b"")
    try:
        with selectors.DefaultSelector() as poll:
            for name in buffers:
                poll.register(getattr(process, name), selectors.EVENT_READ, name)
            if process.stdin:
                os.set_blocking(process.stdin.fileno(), False)
                poll.register(process.stdin, selectors.EVENT_WRITE, "stdin")
            while poll.get_map():
                left = deadline - time.monotonic()
                if left <= 0:
                    raise subprocess.TimeoutExpired(process.args[0], timeout)
                for key, _ in poll.select(left):
                    name, stream = key.data, key.fileobj
                    if name == "stdin":
                        if remaining:
                            try:
                                remaining = remaining[os.write(stream.fileno(), remaining[:65536]):]
                            except BlockingIOError:
                                continue
                            except BrokenPipeError:
                                remaining = remaining[len(remaining):]
                        if not remaining:
                            poll.unregister(stream)
                            stream.close()
                        continue
                    output = buffers[name]
                    chunk = os.read(stream.fileno(), min(65536, limits[name] - len(output) + 1))
                    if not chunk:
                        poll.unregister(stream)
                    elif len(output) + len(chunk) > limits[name]:
                        raise OutputLimit(f"{process.args[0]} exceeded its {name} budget ({limits[name]} bytes)")
                    else:
                        output.extend(chunk)
                        if on_output:
                            on_output(name, chunk)
        try:
            process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise subprocess.TimeoutExpired(process.args[0], timeout) from None
    except BaseException:
        kill_group(process)
        process.wait(timeout=5)
        raise
    finally:
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()
    stdout, stderr = (bytes(buffers[name]) for name in ("stdout", "stderr"))
    if text:
        stdout, stderr = (data.decode(errors="replace").replace("\r\n", "\n").replace("\r", "\n")
                          for data in (stdout, stderr))
    return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)


def run(argv, *, timeout, input=None, cwd=None, env=None, check=False, **limits):
    process = spawn(argv, input=input, cwd=cwd, env=env)
    result = collect(process, timeout=timeout, input=input, **limits)
    if check:
        # Callers with sensitive output can handle nonzero results and redact diagnostics.
        result.check_returncode()
    return result


def diagnostic_tail(text, secrets=(), limit=6000):
    for value in secrets:
        if value:
            text = text.replace(value, "[redacted]")
    return text[-limit:]
