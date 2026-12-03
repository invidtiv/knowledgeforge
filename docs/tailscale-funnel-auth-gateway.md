# Superseded: Tailscale Funnel Auth Gateway

KnowledgeForge no longer supports public Internet or Tailscale Funnel exposure.

The active deployment must bind the auth gateway only to the host's Tailscale
IPv4 address. Nginx Proxy Manager, the Unix-socket bridge, Funnel, public DNS,
and wildcard listeners are not part of the supported path.

Use [Tailscale-private deployment](tailscale-private-deployment.md) for the
current server runbook and [remote MCP client configuration](remote-mcp-client-configs.md)
for remote PCs.

If the former public hostname or `0.0.0.0:8744` becomes reachable again, treat
that as a security regression.
