"""Load HA before pytest plugins so HA 2026.11 can alias httpx safely."""
import sys

import homeassistant  # noqa: F401  # Must run before pytest's plugin discovery.
import pytest

raise SystemExit(pytest.main(sys.argv[1:]))
