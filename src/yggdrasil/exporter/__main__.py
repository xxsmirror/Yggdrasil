"""Allow ``python -m yggdrasil.exporter`` (and thus ``python -m yggdrasil.exporter``)."""

from yggdrasil.exporter.cli import app

if __name__ == "__main__":
    app()
