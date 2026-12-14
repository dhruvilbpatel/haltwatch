# Telegram alerts

Haltwatch sends each workspace owner an alert on Telegram when an incident opens, with
buttons that act on the agent:

| Incident | Buttons |
| --- | --- |
| A budget or a loop paused the agent | Resume, Kill, Acknowledge |
| A budget alert | Pause, Acknowledge |
| A stuck run | Kill, Acknowledge |
| An approval | Approve, Deny |

Kill asks for confirmation. Messages are edited as the incident changes, and a reply arrives
when it recovers or someone else acts.

## Set it up

1. **Create a bot** with [@BotFather](https://t.me/BotFather) and copy its token.
2. **Give it to Haltwatch.** Put the token in `HALTWATCH_TELEGRAM_BOT_TOKEN` in `.env`, and
   run `docker compose up -d --wait` again. Only one Haltwatch server may use a bot token.
3. **Link your account.** In the dashboard, open **Account → Link Telegram**, then scan the
   QR code or open the link and press **Start**.
4. **Choose what reaches you** under **Alert preferences**.

## If Telegram is down

Messages are retried with backoff, then marked failed. Everything is still on the dashboard,
and approvals with no answer expire as denied.
