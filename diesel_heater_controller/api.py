import asyncio
import hmac
import json

from aiohttp import WSMsgType, web

from .core import Conflict, encode
from .health import watch_service


def application(heaters, store, token, *, bluetooth_recovery=False):
    if not isinstance(token, str) or len(token) < 32 or not token.isascii():
        raise ValueError("Use a strong local token")

    @web.middleware
    async def auth(req, handler):
        if req.headers.get("Origin") or not hmac.compare_digest(
            req.headers.get("Authorization", "").encode(), ("Bearer " + token).encode()
        ):
            raise web.HTTPUnauthorized()
        try:
            return await handler(req)
        except Conflict as exc:
            raise web.HTTPConflict(text=str(exc))
        except (ValueError, TypeError, OverflowError):
            raise web.HTTPBadRequest(text="Invalid request")

    app = web.Application(middlewares=[auth], client_max_size=65536)

    def device(req):
        h = heaters.get(req.match_info["id"])
        if not h:
            raise web.HTTPNotFound()
        return h

    async def index(req):
        return web.json_response([h.snapshot() for h in heaters.values()])

    async def detail(req):
        return web.json_response(device(req).snapshot())

    async def health(req):
        rows = store.db.execute(
            "SELECT seq,body FROM events WHERE heater=? AND kind='health' ORDER BY seq DESC LIMIT 100",
            (device(req).id,),
        )
        return web.json_response(
            [dict(json.loads(body), sequence=seq) for seq, body in rows]
        )

    async def history(req):
        return web.json_response(
            store.history(
                device(req).id, max(1, min(3600, int(req.query.get("limit", 100))))
            )
        )

    async def profile(req):
        h = device(req)
        if req.method == "PUT":
            spec = await req.json()
            async with h.lock:
                return web.json_response(h.schedule.save(spec))
        return web.json_response(h.schedule.profile)

    async def profiles(req):
        h = device(req)
        if req.method == "PUT":
            cmd = await req.json()
            async with h.lock:
                return web.json_response(h.schedule.profiles.update(cmd))
        return web.json_response(h.schedule.profiles.read())

    async def maintenance(req):
        h = device(req)
        return web.json_response(await h.maintenance.action(await req.json()))

    async def post(req):
        cmd = await req.json()
        return web.json_response(await device(req).command(cmd))

    async def lookup(req):
        r = store.lookup(req.match_info["key"])
        if not r:
            raise web.HTTPNotFound()
        return web.json_response(r)

    async def events(req):
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(req)
        # Leave room for simultaneous updates across the whole installation.
        q = asyncio.Queue(maxsize=max(128, 4 * len(heaters)))
        store.listeners.add(q)

        async def send():
            while (event := await q.get()) is not None:
                await ws.send_str(encode(event))
            await ws.close(code=1013)

        task = asyncio.create_task(send())
        try:
            async for msg in ws:
                if msg.type in (WSMsgType.TEXT, WSMsgType.BINARY):
                    await ws.close(code=1008)
        finally:
            store.listeners.discard(q)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return ws

    async def workers(app):
        probes = {}
        for h in heaters.values():
            h.health.startup()
            probe = getattr(h.driver, "service_status", None)
            if probe is not None:
                probes.setdefault(probe, []).append(h)
        tasks = [asyncio.create_task(h.run()) for h in heaters.values()]
        tasks.extend(
            asyncio.create_task(
                watch_service(probe, targets, recovery=bluetooth_recovery)
            )
            for probe, targets in probes.items()
        )
        tasks.extend(asyncio.create_task(h.schedule.run()) for h in heaters.values())
        tasks.extend(asyncio.create_task(h.maintenance.run()) for h in heaters.values())
        yield
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        store.db.close()

    app.cleanup_ctx.append(workers)
    app.add_routes(
        [
            web.get("/v1/heaters", index),
            web.get("/v1/heaters/{id}", detail),
            web.get("/v1/heaters/{id}/history", history),
            web.get("/v1/heaters/{id}/health", health),
            web.post("/v1/heaters/{id}/commands", post),
            web.put("/v1/heaters/{id}/maintenance", maintenance),
            web.get("/v1/commands/{key}", lookup),
            web.get("/v1/events", events),
            web.get("/v1/heaters/{id}/profiles", profiles),
            web.put("/v1/heaters/{id}/profiles", profiles),
            web.get("/v1/heaters/{id}/profile", profile),
            web.put("/v1/heaters/{id}/profile", profile),
        ]
    )
    return app
