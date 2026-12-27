"""Optional local web console for Yggdrasil (requires the ``[ui]`` extra).

This package is an isolated optional add-on: core layers, plugins and the
commercial ``exporter`` never import it, and it is loaded lazily only by the
``ygg ui`` CLI command.
"""
