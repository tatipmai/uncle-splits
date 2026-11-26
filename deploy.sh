#!/bin/sh
# Deploy Uncle Splits to a Fly.io Sprite. Needs the sprite CLI, logged in (sprite login).
# Usage: ./deploy.sh <fly-org> [sprite-name]
set -eu
ORG="${1:?usage: ./deploy.sh <fly-org> [sprite-name]}"
NAME="${2:-uncle-splits}"
S="-o $ORG -s $NAME"
cd "$(dirname "$0")"

sprite list -o "$ORG" 2>/dev/null | grep -qw "$NAME" || sprite create -o "$ORG" "$NAME"
sprite file push $S -p coach.py /home/sprite/uncle/coach.py
sprite exec --no-stdin $S -- python3 /home/sprite/uncle/coach.py setup

if sprite exec --no-stdin $S -- sprite-env services get uncle >/dev/null 2>&1; then
  sprite exec --no-stdin $S -- sprite-env services restart uncle
else
  sprite exec --no-stdin $S -- sprite-env services create uncle --cmd python3 \
    --args "/home/sprite/uncle/coach.py,serve" --dir /home/sprite/uncle \
    --env "COACH_DATA=/home/sprite/coach-data" --http-port 8080
fi

# Telegram and the outside clock must reach it without a Fly login.
# Every route except "/" checks its own secret.
sprite config update $S --url-auth public
sprite info $S
