# Home Assistant test suites

Use Python 3.14 in an isolated environment. CI pins
`pytest-homeassistant-custom-component==0.13.371` for Core 2026.10.0 and
the official `pytest-homeassistant==2026.11.0` for Core 2026.11.0. Install
`requirements_test.txt` together with exactly one matching harness; do not
install both harnesses in the same environment. The test configuration maps
the existing common-helper imports to the official package on 2026.11 without
changing fixtures or test expectations. Then install the requirement printed by
`python .github/scripts/frontend_requirement.py`.

Run maintained tests with:

```sh
python .github/scripts/run_ha_tests.py -q --ha-suite=maintained --continue-on-collection-errors
```

Run legacy integration tests separately with:

```sh
python .github/scripts/run_ha_tests.py -q --ha-suite=legacy --continue-on-collection-errors
```

A client's last activity is written and read in Home Assistant's time zone,
which the test harness sets, so neither suite depends on the time zone of the
host.

`tests/conftest.py` lists the legacy modules inherited from PR #325. Selection
happens before import: broken legacy imports do not block collection of the
maintained suite. New test modules join the maintained suite by default. Remove
an old module from the legacy list only after reviewing its expectations and
getting it to pass. Running pytest without `--ha-suite` still collects both
suites normally.

Both maintained and legacy CI jobs on each version must pass. Each job publishes its
JUnit report even on failure; the legacy job does not use `continue-on-error`.
The pytest step allows 20 minutes: the unmodified HA 2026.11 legacy suite
exceeded the former 10-minute limit locally. `faulthandler_timeout=60` remains
enabled to reveal stalled tests in the logs.
The three standalone test modules are excluded only when
`--ha-suite` is selected because `validate.yml` already runs them directly,
together with frontend packaging, HACS and hassfest checks.

The MiWiFi classic device trigger is tested through the device automation
loader and with real HA event filtering and unsubscribe behavior. Manual YAML
automation testing used a simulated response event, not a router request. The
new target-based trigger picker uses a different API and is outside this change.
