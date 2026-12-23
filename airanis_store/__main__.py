"""python -m airanis_store: serve the store with the configuration of store.toml / environment."""
import logging
import os

import uvicorn

from . import config
from .app import create_app


def main() -> None:
    logging.basicConfig(level=os.environ.get("AIRANIS_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = config.load()
    uvicorn.run(create_app(cfg), host=cfg.host, port=cfg.port, log_level="warning")


if __name__ == "__main__":
    main()
