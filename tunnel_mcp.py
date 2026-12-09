"""Stdio MCP for publishing an agent's local HTTP previews."""

import asyncio
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import secrets
import signal
from tempfile import TemporaryDirectory
from typing import Annotated, Literal
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

import anyio
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field


CLIENT = Path(__file__).resolve().with_name('tunnel')
HOSTNAME = re.compile(r'[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?')
START_TIMEOUT = 45
PROBE_TIMEOUT = 3
STOP_TIMEOUT = 5


@dataclass(frozen=True)
class TunnelStatus:
    tunnel_id: str
    url: str
    port: int
    state: Literal['running', 'stopped', 'exited']
    http_status: int | None = None


@dataclass
class Preview:
    tunnel_id: str
    url: str
    port: int
    process: asyncio.subprocess.Process
    scratch: TemporaryDirectory[str]
    registered: asyncio.Event = field(default_factory=asyncio.Event)
    stop_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    watcher: asyncio.Task[None] = field(init=False)
    stopped: bool = False

    def status(self, http_status: int | None = None) -> TunnelStatus:
        state = 'running'
        if self.stopped:
            state = 'stopped'
        elif self.process.returncode is not None:
            state = 'exited'
        return TunnelStatus(self.tunnel_id, self.url, self.port, state, http_status)

    async def watch(self) -> None:
        # frpc v0.71.0 logs this after the server accepts the proxy. The
        # tunnel script prints its proposed URL before connecting to frps.
        marker = f'[{self.tunnel_id}] start proxy success'.encode()
        suffix = b''
        try:
            assert self.process.stdout is not None
            while chunk := await self.process.stdout.read(4096):
                if not self.registered.is_set():
                    window = suffix + chunk
                    if marker in window:
                        self.registered.set()
                    suffix = window[-len(marker):]
            await self.process.wait()
        finally:
            self.registered.set()
            self.scratch.cleanup()

    async def stop(self) -> TunnelStatus:
        async with self.stop_lock:
            if not self.watcher.done():
                with suppress(ProcessLookupError):
                    os.killpg(self.process.pid, signal.SIGTERM)
                try:
                    await asyncio.wait_for(asyncio.shield(self.watcher), STOP_TIMEOUT)
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        os.killpg(self.process.pid, signal.SIGKILL)
                    await self.watcher
            self.stopped = True
            return self.status()


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def probe_https(url: str) -> int | None:
    opener = build_opener(NoRedirect())
    try:
        with opener.open(Request(url, method='HEAD'), timeout=PROBE_TIMEOUT) as response:
            return response.status
    except HTTPError as error:
        error.close()
        return error.code
    except OSError:
        return None


class TunnelManager:
    def __init__(self) -> None:
        self.previews: dict[str, Preview] = {}
        self.closing = False

    async def start(self, port: int) -> TunnelStatus:
        domain = os.environ.get('TUNNEL_DOMAIN', '')
        if not HOSTNAME.fullmatch(domain):
            raise ToolError('Set TUNNEL_DOMAIN to the tunnel base hostname.')
        for key in ('TUNNEL_SERVER', 'TUNNEL_TOKEN'):
            if not os.environ.get(key):
                raise ToolError(f'Set {key} in the local MCP server environment.')
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection('127.0.0.1', port), PROBE_TIMEOUT)
            writer.close()
            await writer.wait_closed()
        except (OSError, TimeoutError) as error:
            raise ToolError(f'Start the preview on 127.0.0.1:{port} first.') from error

        if self.closing:
            raise ToolError('The tunnel MCP server is shutting down.')
        tunnel_id = 't-' + secrets.token_hex(16)
        with anyio.CancelScope(shield=True):
            scratch = TemporaryDirectory(prefix='tunnel-mcp-')
            try:
                process = await asyncio.create_subprocess_exec(
                    str(CLIENT), 'http', str(port), tunnel_id,
                    env={**os.environ, 'TMPDIR': scratch.name},
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                    start_new_session=True,
                )
            except BaseException:
                scratch.cleanup()
                raise
            preview = Preview(tunnel_id, f'https://{tunnel_id}.{domain.lower()}', port, process, scratch)
            self.previews[tunnel_id] = preview
            preview.watcher = asyncio.create_task(preview.watch())

        try:
            async with asyncio.timeout(START_TIMEOUT):
                if self.closing:
                    raise ToolError('The tunnel MCP server is shutting down.')
                await preview.registered.wait()
                while process.returncode is None and not self.closing:
                    http_status = await asyncio.to_thread(probe_https, preview.url)
                    if process.returncode is None and http_status is not None and http_status not in (502, 503, 504):
                        return preview.status(http_status)
                    await asyncio.sleep(0.5)
                raise ToolError('The tunnel client exited before the preview became reachable.')
        except BaseException as error:
            with anyio.CancelScope(shield=True):
                await preview.stop()
            self.previews.pop(tunnel_id, None)
            if isinstance(error, TimeoutError):
                raise ToolError('Timed out waiting for the tunnel registration and HTTPS response.') from error
            raise

    def get(self, tunnel_id: str) -> Preview:
        try:
            return self.previews[tunnel_id]
        except KeyError as error:
            raise ToolError('Unknown tunnel ID for this MCP session.') from error

    async def close(self) -> None:
        self.closing = True
        with anyio.CancelScope(shield=True):
            await asyncio.gather(*(preview.stop() for preview in self.previews.values()))


@asynccontextmanager
async def lifespan(_server: FastMCP):
    manager = TunnelManager()
    try:
        yield manager
    finally:
        await manager.close()


server = FastMCP('Preview Tunnel', lifespan=lifespan)


@server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
async def tunnel_start(ctx: Context, port: Annotated[int, Field(strict=True, ge=1, le=65535)]) -> TunnelStatus:
    """Publish a preview already running on loopback over HTTPS. Anyone with the URL can visit it."""
    return await ctx.request_context.lifespan_context.start(port)


@server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True))
async def tunnel_check(ctx: Context, tunnel_id: str) -> TunnelStatus:
    """Check whether this session's tunnel process is running and get its public HTTPS response status."""
    preview = ctx.request_context.lifespan_context.get(tunnel_id)
    if preview.process.returncode is None and not preview.stopped:
        return preview.status(await asyncio.to_thread(probe_https, preview.url))
    return preview.status()


@server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True))
async def tunnel_stop(ctx: Context, tunnel_id: str) -> TunnelStatus:
    """Stop the preview tunnel identified by a tunnel ID returned to this MCP session."""
    preview = ctx.request_context.lifespan_context.get(tunnel_id)
    with anyio.CancelScope(shield=True):
        return await preview.stop()


async def serve() -> None:
    loop = asyncio.get_running_loop()
    task = asyncio.create_task(server.run_stdio_async())
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        await task
    except asyncio.CancelledError:
        pass
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


if __name__ == '__main__':
    asyncio.run(serve())
