#!/usr/bin/env bash
# One headless-Chrome screenshot.  shot.sh <url> <out.png> [width] [height] [dark] [full]
exec node "$(dirname "$(readlink -f "$0")")/browser.mjs" shot "$@"
