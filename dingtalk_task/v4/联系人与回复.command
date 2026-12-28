#!/bin/zsh -f
cd "${0:A:h}" || exit 1
exec python3 -B personal_panel.py
