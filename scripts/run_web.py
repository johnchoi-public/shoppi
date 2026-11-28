"""Start the web app on http://127.0.0.1:8000 (override with SHOPPI_HOST / SHOPPI_PORT).

One worker, on purpose: the sign-in rate limits live in this process's memory.
SHOPPI_MAX_CONNECTIONS caps how many connections are served at once (extra ones
get a 503 instead of piling up), which bounds what slow or oversized requests
can tie up; request bodies themselves are capped in shoppi/web/security.py.
"""

import os

import uvicorn

if __name__ == "__main__":
    uvicorn.run("shoppi.web.app:build_app", factory=True, host=os.environ.get("SHOPPI_HOST", "127.0.0.1"),
                port=int(os.environ.get("SHOPPI_PORT", "8000")),
                limit_concurrency=int(os.environ.get("SHOPPI_MAX_CONNECTIONS", "200")),
                timeout_keep_alive=15)
