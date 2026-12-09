"""An Agent Client Protocol (ACP) adapter for Freehand.

An ACP client (an editor such as Zed) starts `freehand-acp` and speaks ACP to it over standard input and output. For
each prompt the adapter runs `freehand -p - --json` (with `--resume` after the first one) and turns the events it
prints into ACP session updates. Freehand itself is not changed and not imported: the adapter depends only on the
headless JSON events, which Freehand versions with a schema number.
"""

__version__ = "0.2.0"
