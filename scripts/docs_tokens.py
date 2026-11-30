#!/usr/bin/env python3
"""Put the project's design tokens into the documentation build.

The shared colours and typeface are set in one file, the dashboard's
cpersona/dashboard/static/tokens.css, which ships in the package. The
documentation loads it as stylesheets/tokens.css, ahead of extra.css, which maps
the theme's variables onto it. This hook adds the file to the build from where
it lives, so there is no second copy under docs/ to fall out of step with the
one the dashboard reads.

A build without this hook still succeeds: the page asks for a stylesheet that is
not there and falls back to the theme's own colours. tests/test_design_tokens.py
is what makes that red, by checking that mkdocs.yml lists both the hook and the
stylesheet.
"""

from __future__ import annotations

from pathlib import Path

from mkdocs.structure.files import File

TOKENS = Path(__file__).resolve().parent.parent / "cpersona" / "dashboard" / "static" / "tokens.css"
SITE_PATH = "stylesheets/tokens.css"


def on_files(files, config):
    files.append(File.generated(config, SITE_PATH, abs_src_path=str(TOKENS)))
    return files
