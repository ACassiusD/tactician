# Local MCP and optional private tunnel

The MCP service exposes `get_evidence_bundle` and `get_personal_game_timeline` over Streamable HTTP. Index the fictional demo from the README, then run:

```sh
uvicorn tactician.mcp_server:app --host 127.0.0.1 --port 8001
```

The MCP service relies on loopback isolation rather than REST bearer middleware. Do not expose port 8001 directly to the Internet. Local users and workloads must be trusted. Clients connect to `http://127.0.0.1:8001/mcp`; `/health` provides a minimal health endpoint.

For an operator-controlled private deployment, the installer in `deploy/` is a reference for a compatible, separately installed tunnel runtime. Review the installer and the current runtime documentation before use. Create a loopback-only profile through the runtime's normal setup. No profile or runtime key is shipped here.

With an existing profile, the reference commands are:

```sh
sudo bash deploy/install-tactician-tunnel-service /home/operator/.config/tunnel-client/tactician.yaml
sudoedit /etc/tactician/tunnel-client.key
sudo systemctl enable --now tactician-tunnel-client.service
```

The protected key file must contain only the existing OpenAI tunnel runtime key's raw value. Never put it in source files, logs, screenshots, or issues. The launcher passes a credential-file path rather than the key value as a command argument. The reference unit uses systemd credential delivery and a dedicated account.

After configuration, test from a fresh client session: list tools, invoke `get_evidence_bundle` against fictional demo data, and inspect source coverage and timestamps. Verify that no public MCP listener was added. Local tests do not establish a remote client's configuration.
