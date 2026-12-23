#!/bin/bash
PY=/opt/python/current/bin/python3
mkdir -p /logs/verifier
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 "$PY" -I -m pytest -c /dev/null --rootdir /verifier --noconftest -p ctrf.main --ctrf /logs/verifier/ctrf.json /verifier/test_outputs.py -rA -v
if [ $? -eq 0 ]; then echo 1 > /logs/verifier/reward.txt; else echo 0 > /logs/verifier/reward.txt; fi
exit 0
