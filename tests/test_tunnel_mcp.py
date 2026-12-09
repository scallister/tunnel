import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import platform
import sys
import tempfile
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


ROOT = Path(__file__).resolve().parents[1]


class TunnelMCPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.env = {key: value for key, value in os.environ.items() if not key.startswith('TUNNEL_')}
        self.env.update(XDG_DATA_HOME=str(self.root), TUNNEL_DOMAIN='example.com',
                        TUNNEL_SERVER='control.example.com', TUNNEL_TOKEN='fixture-only')
        arch = {'x86_64': 'amd64', 'aarch64': 'arm64'}[platform.machine()]
        fake_frpc = self.root / 'private-tunnel' / f'frpc-0.71.0-{arch}'
        fake_frpc.parent.mkdir()
        fake_frpc.write_text('''#!/usr/bin/env python3
import json, os, pathlib, sys, time, tomllib
path = pathlib.Path(sys.argv[2])
proxy = tomllib.loads(path.read_text())['proxies'][0]
capture = {'pid': os.getpid(), 'path': str(path), 'name': proxy['name'], 'target': proxy['localIP'], 'port': proxy['localPort']}
pathlib.Path(os.environ['XDG_DATA_HOME'], 'mcp-capture.json').write_text(json.dumps(capture))
if os.environ.get('TEST_FRPC_MODE') == 'fail':
    print('login failed: fixture-only', flush=True)
    sys.exit(1)
if os.environ.get('TEST_FRPC_MODE') != 'hang':
    print(f"[{proxy['name']}] start proxy success", flush=True)
while True:
    time.sleep(1)
''')
        fake_frpc.chmod(0o755)
        self.listener = await asyncio.start_server(self.close_client, '127.0.0.1', 0)
        self.addAsyncCleanup(self.close_listener)
        self.port = self.listener.sockets[0].getsockname()[1]

    @staticmethod
    async def close_client(_reader, writer):
        writer.close()
        await writer.wait_closed()

    async def close_listener(self):
        self.listener.close()
        await self.listener.wait_closed()

    @asynccontextmanager
    async def connect(self, *, timeout=4):
        launcher = (
            'import asyncio, tunnel_mcp; '
            f'tunnel_mcp.START_TIMEOUT = {timeout}; '
            'tunnel_mcp.probe_https = lambda url: 200; '
            'asyncio.run(tunnel_mcp.serve())'
        )
        stdio = StdioServerParameters(command=sys.executable, args=['-c', launcher],
                                      cwd=str(ROOT), env=self.env)
        async with stdio_client(stdio) as (read, write):
            async with ClientSession(read, write) as client:
                await client.initialize()
                yield client

    def capture(self):
        return json.loads((self.root / 'mcp-capture.json').read_text())

    def assert_cleaned_up(self, capture):
        self.assertFalse(Path(capture['path']).exists())
        self.assertFalse(Path(f'/proc/{capture["pid"]}').exists())

    async def test_start_check_stop_over_stdio(self):
        async with self.connect() as client:
            definitions = {tool.name: tool for tool in (await client.list_tools()).tools}
            self.assertEqual(set(definitions), {'tunnel_start', 'tunnel_check', 'tunnel_stop'})
            port_schema = definitions['tunnel_start'].inputSchema['properties']['port']
            self.assertEqual(port_schema['minimum'], 1)
            self.assertEqual(port_schema['maximum'], 65535)

            started = (await client.call_tool('tunnel_start', {'port': self.port})).structuredContent
            capture = self.capture()
            tunnel_id = started['tunnel_id']
            self.assertEqual(started, {'tunnel_id': tunnel_id, 'url': f'https://{tunnel_id}.example.com',
                                       'port': self.port, 'state': 'running', 'http_status': 200})
            self.assertEqual((capture['target'], capture['port']), ('127.0.0.1', self.port))
            self.assertEqual(capture['name'], tunnel_id)

            checked = (await client.call_tool('tunnel_check', {'tunnel_id': tunnel_id})).structuredContent
            self.assertEqual(checked, started)
            async with self.connect() as other_client:
                for name in ('tunnel_check', 'tunnel_stop'):
                    refused = await other_client.call_tool(name, {'tunnel_id': tunnel_id})
                    self.assertTrue(refused.isError)
            self.assertTrue(Path(f'/proc/{capture["pid"]}').exists())

            for name in ('tunnel_stop', 'tunnel_stop', 'tunnel_check'):
                stopped = (await client.call_tool(name, {'tunnel_id': tunnel_id})).structuredContent
                self.assertEqual(stopped['state'], 'stopped')
            self.assert_cleaned_up(capture)

    async def test_close_reaps_active_tunnel(self):
        async with self.connect() as client:
            started = await client.call_tool('tunnel_start', {'port': self.port})
            self.assertFalse(started.isError)
            capture = self.capture()
        self.assert_cleaned_up(capture)

    async def test_rejects_unready_local_preview(self):
        await self.close_listener()
        async with self.connect() as client:
            result = await client.call_tool('tunnel_start', {'port': self.port})
            self.assertTrue(result.isError)
            self.assertIn('Start the preview', result.content[0].text)
            self.assertFalse((self.root / 'mcp-capture.json').exists())

    async def test_failed_registration_keeps_child_output_private(self):
        self.env['TEST_FRPC_MODE'] = 'fail'
        async with self.connect() as client:
            result = await client.call_tool('tunnel_start', {'port': self.port})
            self.assertTrue(result.isError)
            self.assertIn('exited before', result.content[0].text)
            self.assertNotIn('fixture-only', result.content[0].text)
            self.assert_cleaned_up(self.capture())

    async def test_timing_out_reaps_unregistered_process(self):
        self.env['TEST_FRPC_MODE'] = 'hang'
        async with self.connect(timeout=1) as client:
            result = await client.call_tool('tunnel_start', {'port': self.port})
            self.assertTrue(result.isError)
            self.assertIn('Timed out waiting', result.content[0].text)
            self.assert_cleaned_up(self.capture())
