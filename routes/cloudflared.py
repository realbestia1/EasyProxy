"""Admin API routes for the built-in Cloudflare Tunnel."""

from aiohttp import web

from services import cloudflared_tunnel
from services.proxy_shared import admin_guard as admin, json_response


def setup_cloudflared_routes(app: web.Application) -> None:
    """Register Cloudflare Tunnel admin endpoints."""

    @admin
    async def status(request):
        return json_response(cloudflared_tunnel.status())

    @admin
    async def start(request):
        try:
            tunnel = await cloudflared_tunnel.start()
            return json_response({
                "status": "started",
                "tunnel": tunnel,
                "warning": tunnel.get("warning"),
            })
        except cloudflared_tunnel.TunnelError as exc:
            return json_response({"error": str(exc), "tunnel": cloudflared_tunnel.status()}, status=400)

    @admin
    async def stop(request):
        tunnel = await cloudflared_tunnel.stop()
        return json_response({"status": "stopped", "tunnel": tunnel})

    @admin
    async def update_config(request):
        try:
            payload = await request.json()
        except Exception:
            return json_response({"error": "Invalid JSON"}, status=400)
        if not isinstance(payload, dict):
            return json_response({"error": "Invalid JSON payload"}, status=400)
        try:
            cloudflared_tunnel.save_tunnel_config(payload)
            return json_response({"status": "ok", "tunnel": cloudflared_tunnel.status()})
        except cloudflared_tunnel.TunnelError as exc:
            return json_response({"error": str(exc)}, status=400)

    @admin
    async def logs(request):
        return json_response({"logs": cloudflared_tunnel.logs()})

    app.router.add_get("/api/admin/tunnel/status", status)
    app.router.add_post("/api/admin/tunnel/start", start)
    app.router.add_post("/api/admin/tunnel/stop", stop)
    app.router.add_post("/api/admin/tunnel/config", update_config)
    app.router.add_get("/api/admin/tunnel/logs", logs)


__all__ = ["setup_cloudflared_routes"]
