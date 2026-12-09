# tunnel

A private tunnel script, not for public use.

This Linux client forwards a local HTTP service through an existing private
[frp](https://github.com/fatedier/frp) server. The server must already provide
subdomain routing and HTTPS termination. This repository contains no deployment
domain, server address, or authentication token.

## Configuration

Supply configuration through the process environment. Keep real values outside
this repository, for example in your shell configuration or secret manager.
The script does not load `.env` files.

| Variable | Meaning | Default |
| --- | --- | --- |
| `TUNNEL_DOMAIN` | Base domain for generated HTTPS URLs | Required |
| `TUNNEL_SERVER` | frp control-server hostname | Required |
| `TUNNEL_TOKEN` | Server authentication token | Required |
| `TUNNEL_SERVER_PORT` | Control-server port | `443` |
| `TUNNEL_PROTOCOL` | frp transport: `tcp`, `kcp`, `quic`, `websocket`, or `wss` | `wss` |
| `TUNNEL_NAME` | Optional tunnel name when no positional name is supplied | Random |

No real values are prefilled. Domain and server values must not include a URL
scheme, path, or port. The token authenticates tunnel registration; it does **not**
protect visitors to the forwarded HTTP service.

## Usage

Once the required environment variables are set:

```sh
./tunnel http 8080
./tunnel http 8080 myapp
./tunnel http localhost:8080 myapp
./tunnel --help
```

The script prints an HTTPS URL such as `https://t-myapp.example.com` and stays in
the foreground. Stop it with Ctrl+C. Multiple instances can run with different
names. Names are lowercased and prefixed with `t-` automatically.

Local targets must use plain HTTP; IPv6 targets are not supported.

Requires Linux (amd64 or arm64), Bash 4+, `curl`, `sha256sum`, `tar`, and standard
Unix utilities. The pinned frp 0.71.0 client is downloaded on first use, checked
against its pinned SHA-256 checksum, and cached under
`${XDG_DATA_HOME:-$HOME/.local/share}/private-tunnel`. A temporary configuration
file is owner-readable only and removed when the client exits.

## Preview tunnel MCP

Run the stdio server on the same machine or in the same agent environment as the preview. It uses the tunnel configuration above and requires Python 3.11 or newer in addition to the Linux client dependencies.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-mcp.txt
```

Configure a local stdio MCP server with the venv's Python as its command and the absolute path to `tunnel_mcp.py` as its argument. For example, in Codex configuration:

```toml
[mcp_servers.preview_tunnel]
command = "/absolute/path/tunnel/.venv/bin/python"
args = ["/absolute/path/tunnel/tunnel_mcp.py"]
env_vars = ["TUNNEL_DOMAIN", "TUNNEL_SERVER", "TUNNEL_TOKEN", "TUNNEL_SERVER_PORT", "TUNNEL_PROTOCOL", "XDG_DATA_HOME"]
tool_timeout_sec = 60
```

Supply those variables to the MCP host through its existing environment or secret configuration. Start the preview HTTP server on loopback before calling the MCP tools.

| Tool | Input | Result |
| --- | --- | --- |
| `tunnel_start` | `port` | Registers a randomly named tunnel for `127.0.0.1:<port>` and returns its ID, public URL, and HTTPS response status once reachable. |
| `tunnel_check` | `tunnel_id` | Returns the tunnel process state and the latest public HTTPS response status, when available. |
| `tunnel_stop` | `tunnel_id` | Stops the tunnel and releases its client process and temporary configuration. |

Tunnel IDs belong to the MCP session that creates them. Closing the session stops its remaining tunnels. Anyone with the public URL can reach the forwarded service while its tunnel is active.

### Private installation

Grant each agent environment read access to `scallister/tunnel` and install from an authenticated checkout, for example with `gh repo clone scallister/tunnel`. Configure its MCP host against the installed paths above. The running MCP uses that checkout and downloads the pinned `frpc` release from upstream GitHub as needed.

Verify a clean authenticated install in each environment before changing repository visibility. Werewolf and Oh Ship currently have checked-in copies of the CLI, so their current script-based preview instructions can continue while their MCP installs are being set up.

## Tests

```sh
.venv/bin/python -m unittest discover -s tests -v
```

The tests exercise the CLI and stdio MCP with a fake local client and test-only credentials.
