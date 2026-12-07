# Ocelescope plugins

Put Ocelescope plugins here: a plugin `.zip` (from a plugin's GitHub release,
or built with `ocelescope build` from a plugin repository) or an unpacked
plugin package (a folder with `__init__.py`). The bridge picks up changes
without a restart.

A different folder can be set with `MATE_OCELESCOPE_PLUGIN_DIR`.

Plugins are code that runs on the server with its file access. Only install
plugins you trust.
