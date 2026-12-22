"""Tests for the web UI page assembly (habridge.webui).

Covers the regression that broke every management button in production:
a ``\\n`` escape inside a JS chunk of the (non-raw) Python source was eaten
by Python, leaving a raw newline inside a JS string literal — a SyntaxError
that killed the *entire* script block, so no click handlers attached and the
page silently did nothing. The chunks are therefore scanned for escapes
Python would consume, and the rendered page is smoke-checked for the
interactive wiring.

Functions:
    WebuiJsChunksTest: no Python-eaten escapes in JS chunks; rendered page
        keeps its event wiring.
"""

import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from habridge import webui  # noqa: E402

_WEBUI_SRC = os.path.join(os.path.dirname(os.path.abspath(webui.__file__)), "webui.py")


class WebuiJsChunksTest(unittest.TestCase):
    """The JS chunks must survive Python's string parsing untouched."""

    def test_js_chunks_have_no_python_escapes(self):
        """No \\n/\\t/\\r escapes inside JS chunks.

        The chunks live in plain (non-raw) triple-quoted strings, so Python
        would consume such escapes: a \\n becomes a raw newline inside the
        generated JavaScript, which is a SyntaxError and takes down the whole
        <script> block with it. Use \\n (escaped) or string concatenation
        instead — or avoid newlines in the message entirely.
        """
        with open(_WEBUI_SRC, encoding="utf-8") as fh:
            src = fh.read()
        chunks = re.findall(r'(JS_\w+)\s*=\s*"""(.*?)"""', src, re.S)
        self.assertTrue(chunks, "no JS_* chunks found — layout changed?")
        for name, chunk in chunks:
            # (?<!\\) skips intentional \\n (a literal backslash+n for JS).
            bad = re.search(r"(?<!\\)\\[nrt]", chunk)
            if bad is not None:
                self.fail(
                    f"{name} contains a Python-eaten escape at offset {bad.start()}: "
                    "it would break the rendered JavaScript"
                )

    def test_rendered_page_keeps_interactive_wiring(self):
        """The assembled page must contain the button handlers."""
        page = webui.render_page()
        for needle in (
            '$("#backup").addEventListener',
            '$("#restore").addEventListener',
            '$("#upgrade").addEventListener',
            '$("#linkToggle").addEventListener',
            'data-panel="admin"',
            "setInterval(loadEvents, 5000)",
        ):
            self.assertIn(needle, page, f"rendered page is missing {needle!r}")


if __name__ == "__main__":
    unittest.main()