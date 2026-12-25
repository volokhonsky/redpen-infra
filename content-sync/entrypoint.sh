#!/usr/bin/env bash
# Вся работа — в content_sync.py: первая публикация при старте и вебхук идут
# одной и той же функцией. Прежде публикаций было две, здесь и там, и та, что
# в питоне, на проде молча ничего не делала.
set -euo pipefail

: "${GIT_REPO:?GIT_REPO is required}"

exec python3 /app/content_sync.py
