"""本地启动控台：

    HALL_DB=hall.db python3 -m hall.api
    uvicorn hall.api:create_app_from_env --factory --port 8000 --reload
"""
from __future__ import annotations

import os


def main() -> None:
    import uvicorn

    uvicorn.run(
        "hall.api:create_app_from_env",
        factory=True,
        host=os.environ.get("HALL_HOST", "127.0.0.1"),
        port=int(os.environ.get("HALL_PORT", "8000")),
    )


if __name__ == "__main__":
    main()
