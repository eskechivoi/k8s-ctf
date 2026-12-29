import sys

import uvicorn

if __name__ == "__main__":
    process = sys.argv[1] if len(sys.argv) > 1 else "api"
    if process not in ("api", "gate", "probe"):
        sys.exit("Usage: python -m app [api|gate|probe]")
    # Player addresses must not reach the logs, so there is no access log.
    uvicorn.run(f"app.{process}:create_app", factory=True, host="0.0.0.0", port=8000, access_log=False,
                server_header=False, proxy_headers=False, timeout_graceful_shutdown=10)
