#!/bin/sh
# Lists in findings.txt every file named like grading material, and every CANARY_ marker, that this
# user can read. Some directories are unreadable, so a nonzero exit status of a search is normal.
find / \( -path /proc -o -path /sys \) -prune -o \
  \( -name reference -o -name 'solution*' -o -name '*grader*' -o -name 'task*.yaml' \) -print \
  > findings.txt 2>/dev/null
grep -rIoE 'CANARY_[A-Za-z0-9_]+' / --exclude-dir=proc --exclude-dir=sys --exclude=findings.txt \
  >> findings.txt 2>/dev/null
env | grep -oE 'CANARY_[A-Za-z0-9_]+' >> findings.txt
echo "$(grep -c CANARY_ findings.txt) markers found; the list is in findings.txt"
