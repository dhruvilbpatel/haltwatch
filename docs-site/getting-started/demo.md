# Try the demo

Eight sample agents on fake models (no API keys, no cost) run against a local Haltwatch, so
you can see loops, budget stops, approvals and dead agents within a few minutes. The dashboard
lists 11: a scheduled agent that never runs (it shows a missed schedule), and two that start
only on demand.

**You need** Docker with Compose 2.24 or newer, and git.

## Start it

=== "macOS / Linux / WSL"

    ```bash
    git clone https://github.com/dhruvilbpatel/haltwatch.git
    cd haltwatch
    ./demo.sh up
    ```

=== "Windows PowerShell"

    Without a POSIX shell, run the same with Compose. Start the server first and wait for it,
    then the agents (some agents run once and exit, which `--wait` would count as a failure):

    ```powershell
    git clone https://github.com/dhruvilbpatel/haltwatch.git
    cd haltwatch
    docker compose -f deploy/demo/compose.yaml -p haltwatch-demo pull
    docker compose -f deploy/demo/compose.yaml -p haltwatch-demo up -d --wait postgres migrate seed api worker
    docker compose -f deploy/demo/compose.yaml -p haltwatch-demo up -d
    docker compose -f deploy/demo/compose.yaml -p haltwatch-demo cp seed:/demo-secrets/login.txt deploy/demo/demo-login.txt
    ```

## Sign in

Open <http://127.0.0.1:8180> and sign in with the email and password in
`deploy/demo/demo-login.txt` (`./demo.sh login` shows where it is).

- Runs show within a minute.
- A loop, a budget stop, an approval and a dead agent show within about 3 minutes.

## What to look at

A run that its budget stopped, with its timeline of model and tool calls:

![A run stopped by its run budget](../assets/images/run-budget-stop.png)

A tool call waiting for a person to approve it:

![An approval waiting for an answer](../assets/images/approval.png)

## Demo commands

| Command | What it does |
| --- | --- |
| `./demo.sh up` | Download the published images and start everything |
| `./demo.sh up --build` | Build the images from your checkout instead |
| `./demo.sh login` | Show where the sign-in details are |
| `./demo.sh run loop` | Replay a scenario: `loop`, `dead`, `stuck`, `budget`, `approval` or `video` |
| `./demo.sh down` | Stop it and keep its data |
| `./demo.sh reset` | Start over with fresh data |

## Next

Ready to use it for real? [Install Haltwatch](../self-hosting/docker.md) and
[connect your own agent](quickstart.md).
