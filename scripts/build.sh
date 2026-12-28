#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../dingtalk_task/v4"
clang -fobjc-arc -O2 -framework Cocoa -framework ApplicationServices -lsqlite3 review_popup.m -o review_popup
out=../../build/信笺助手.app/Contents
mkdir -p "$out/MacOS"
cp ../../packaging/workbench.Info.plist "$out/Info.plist"
clang -fobjc-arc -O2 -framework Cocoa -framework Carbon -framework Security \
  -framework ApplicationServices -framework QuartzCore -lsqlite3 workbench4.m -o "$out/MacOS/信笺助手"
