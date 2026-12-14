"""Vercel entry point.

Every /api route, /analytics, /developers and /healthz is rewritten here (see
vercel.json); the pages themselves are static files built by
generate_static.py. The Flask app is served over ASGI because asgiref sends
each chunk a WSGI response yields as soon as it is produced, which lets
/api/download stream progress and then a file larger than Vercel's 4.5 MB
limit for buffered responses.
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from asgiref.wsgi import WsgiToAsgi  # noqa: E402

from app import app as flask_app  # noqa: E402

_wsgi = WsgiToAsgi(flask_app)


async def app(scope, receive, send):
    if scope["type"] == "lifespan":
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return
    elif scope["type"] == "http":
        await _wsgi(scope, receive, send)
