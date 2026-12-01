"""Room booking agent (skeleton): health endpoint only."""

import os

import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route


async def health(_request):
    return JSONResponse({"status": "ok"})


app = Starlette(routes=[Route("/health", health)])

if __name__ == "__main__":
    uvicorn.run(app, host=os.environ.get("AGENT_HOST", "127.0.0.1"), port=int(os.environ.get("AGENT_PORT", "7300")))
