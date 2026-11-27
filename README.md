# Uncle Splits

A weird uncle who reads your Garmin every evening and roasts you on Telegram, by voice.

- Did the workout as planned: suspicious praise.
- Planned zone 1, spent 20 minutes in zone 4: he noticed.
- Skipped it: he wants to know where you were.
- Strength day and no strength session by lunchtime: a short midday cobrança (`COACH_STRENGTH_DAYS`, Mon–Fri by default). Done, or not a strength day: silence.
- Reply with your excuse (text or voice) and he judges it.
- Send a screenshot of your TrainingPeaks week and he learns the plan.
- Sunday night: the week in numbers, plus the running joke.

He never prescribes training. Your coach writes the plan; the uncle only comments on what already happened.

Built for Fly.io's Hacksgiving: one Python file (standard library only) on a [Sprite](https://sprites.dev).
Every outside call goes through Sprite **connectors**, so the code never holds an API key.

## How it fits together

```
GitHub Actions (12:00, 20:00) ──POST /tick──▶ Sprite: coach.py ──▶ connector: garmin      (Garmin Personal API)
Telegram ──webhook──▶ Sprite        │                    ──▶ connector: anthropic   (Claude writes the roast)
                                    │                    ──▶ connector: elevenlabs  (the uncle's voice, your voice notes)
                                    └────────────────────▶ connector: telegram(-files) (send / download)
```

- The planned workout comes from the activity name: TrainingPeaks workouts synced to a Garmin watch keep their name ("Corrida em Zona 1"), and the activity carries minutes per heart-rate zone. For sessions without a name, send the TrainingPeaks week as a screenshot.
- Garmin activity names often start with a place. The uncle drops it, and never sees start times.
- The Sprite sleeps between messages and wakes on each request, so it costs cents.

## Setup

1. **Telegram:** create a bot with [@BotFather](https://t.me/BotFather) and copy its token.
2. **Connectors** (Sprites dashboard → your org → Connectors → Add connection). Give each one access with name prefix `uncle-`.
   | Name | Type | Settings |
   |---|---|---|
   | `garmin` | Custom API | base URL `https://personal.connectapi.garmin.com`, token = Garmin Personal API key, auth method header, prefix `ApiKey` |
   | `telegram` | Custom API | base URL `https://api.telegram.org`, token = bot token, auth method URL path, template `/bot{token}` |
   | `telegram-files` | Custom API | base URL `https://api.telegram.org/file`, same token, URL path, template `/bot{token}` |
   | Anthropic | Anthropic | your API key |
   | `elevenlabs-tts` | Custom API | base URL `https://api.elevenlabs.io`, auth method custom header, header `xi-api-key`, token = ElevenLabs key with Text to Speech, Speech to Text and Voices (read) (free tier is enough). The catalog ElevenLabs connector only allows the agents API. |
3. **Deploy:** `./deploy.sh <your-fly-org>` creates the Sprite `uncle-splits`, starts the service and prints its URL.
4. **Webhook:** `sprite exec -s uncle-splits -- python3 /home/sprite/uncle/coach.py set-webhook <sprite-url>`
5. **Pair:** send your bot the `/start uncle-…` code printed by deploy. Only that chat can talk to the uncle.
6. **Clock:** fork this repo, add secrets `COACH_URL` (the Sprite URL) and `COACH_TICK_KEY` (from `~/coach-data/config.json` on the Sprite).

Settings (environment variables on the service): `COACH_ATHLETE`, `COACH_GOAL`, `COACH_DAILY_AT` (default `20:00`), `COACH_TZ` (default `America/Sao_Paulo`), `COACH_VOICE_NAME` or `COACH_VOICE_ID`, `COACH_TTS_MODEL` (default `eleven_v3`, which performs tags like `[sighs]`), `COACH_TTS_MONTHLY_CHARS` (default 9000, to stay inside ElevenLabs' free tier), `COACH_CLAUDE_MONTHLY_USD` (default 5: the uncle stops calling Claude for the rest of the month once his estimated spend reaches it; `/spent` shows where you are).

Try it without sending anything: `python3 coach.py daily --dry-run` prints the facts the uncle would see.

## License

MIT
