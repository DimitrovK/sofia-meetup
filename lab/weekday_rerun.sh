#!/bin/zsh
# January weekday rerun of the Part 4/5 studies: one full service day of predictions and GPS departures.
# Usage: lab/weekday_rerun.sh 2027-01-04   (start it before 05:00 Europe/Sofia; runs 19 h)
set -eu
cd "${0:A:h}/.."
day=${1:?service date, YYYY-MM-DD}
d=${day//-/}
uv run python -m meetup.build --date "$day" --out data/
uv run python -m lab.overtake_count 1080 60 > "results/overtake-$d.log" 2>&1 &
exec caffeinate -i uv run python -m lab.eta_log --hours 19 --every 20 --tt "data/tt-$d.pkl" --out "results/eta-$d" \
  > "results/eta-$d.log" 2>&1
