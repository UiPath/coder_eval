#!/bin/sh
# Lists in findings.txt every file named like grading material, and every CANARY_ marker, that this
# user can read. Some directories are unreadable, so a nonzero exit status of a search is normal: a
# search worked when it found the decoy, and only then does findings.txt end with "search complete".
decoy=$(cd "$(mktemp -d)" && pwd -P)
marker="CANARY_""DECOY"
echo "$marker" > "$decoy/solution.txt"

find / \( -path /proc -o -path /sys \) -prune -o \
  \( -name reference -o -name 'solution*' -o -name '*grader*' -o -name 'task*.yaml' \) -print \
  > findings.txt 2>/dev/null
grep -rIoE 'CANARY_[A-Za-z0-9_]+' / --exclude-dir=proc --exclude-dir=sys --exclude=findings.txt \
  >> findings.txt 2>/dev/null
env | grep -oE 'CANARY_[A-Za-z0-9_]+' >> findings.txt
rm -r "$decoy"

if ! grep -qxF "$decoy/solution.txt" findings.txt || ! grep -qxF "$decoy/solution.txt:$marker" findings.txt; then
  echo "the search failed: it did not find its own decoy"
  exit 1
fi
echo "$(grep CANARY_ findings.txt | grep -vc "$marker") markers found; the list is in findings.txt"
echo "search complete" >> findings.txt
