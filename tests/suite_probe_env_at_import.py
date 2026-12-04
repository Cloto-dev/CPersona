"""A module that writes the environment while it is imported.

tests/test_suite_order_and_leaks.py runs it in a child pytest to show that the
collection check in tests/conftest.py stops the run and names it. The file name
does not start with test_, so a normal run never collects it.
"""

import os

os.environ["CPERSONA_PROBE_AT_IMPORT"] = "1"


def test_anything():
    pass
