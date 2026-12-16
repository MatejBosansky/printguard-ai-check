# PrintGuard AI Check

A companion service for [PrintGuard](https://github.com/oliverbravery/PrintGuard). When PrintGuard raises a print-failure alert, Claude looks at the photos first, and only real failures reach your phone through Pushbullet. False alarms are just logged.

Claude runs through the Claude Code CLI signed in with **your own Claude subscription**, so no API key or per-call billing is needed. The service needs no PrintGuard plugin: it only reads PrintGuard's REST API.

## How it works

1. While all printers are off, the service asks PrintGuard every 10 minutes whether one has been switched on (PrintGuard reports it online).
2. While a printer is on, it polls PrintGuard's recent alerts every minute, so an alert early in a print is seen quickly. Alerts are checked only while PrintGuard is watching that printer's print.
3. For a new alert it fetches the photo PrintGuard saved for that alert and a fresh frame from the camera. It asks Claude for a verdict: `failure`, `ok` or `unsure`.
4. What happens next depends on the verdict:
   - `failure` goes to Pushbullet with the photo.
   - `unsure` is checked again a few minutes later and goes to Pushbullet only if Claude is still unsure. You can also have it sent at once or only logged.
   - `ok` is only logged.

For Bambu Lab printers Claude can also see a drawing of the sliced print at the current progress, supports included. See [Model preview](#model-preview-bambu-lab-printers).

Safety nets:

- **3-minute guard.** Claude checks one printer at most once every 3 minutes. Alerts in between wait, and the next check covers them.
- **Hourly limit.** At most 10 AI checks run per hour. Above that, alerts wait for the next free check by default, so you get no unchecked notification. You can have them forwarded unchecked or only logged instead.
- **Fail-open.** The alert is forwarded unchecked if the AI check fails, for example when the usage limit is reached, Claude is unreachable, the token is invalid or there is no photo. It can also be retried up to 3 times first, or only logged.
- **Nothing printed yet.** Alerts at 0% progress (heating and levelling) are skipped and use up no AI checks. This can be turned off.

Each PrintGuard monitor (printer camera) is handled on its own, with its own guard, AI on/off switch, notes about the camera view and camera position for the drawing.

Expect notifications to arrive up to about 1 to 1.5 minutes after PrintGuard's alert: the poll interval plus the roughly 10-second check.

## Requirements

- PrintGuard 3.x reachable over HTTP. Its read API is open until you create API tokens. After that, paste a token with `read` scope in the UI.
- Docker. The image builds on arm64, such as a Jetson Orin, and on amd64.
- A Claude Pro or Max subscription.
- A Pushbullet access token.
- Turn off other alert notifications, or false alarms keep arriving: PrintGuard's own "Push notifications" on the monitor, and any notification plugin such as `pushbullet-alerts`.

## Install

1. Copy this folder to the Docker host, for example `git clone https://github.com/MatejBosansky/printguard-ai-check`.
2. Run `./install.sh`, or `sudo ./install.sh` if your user cannot run Docker. It does three things:
   - builds the image `printguard-ai-check:latest` with the latest Claude Code;
   - creates `data/` (mode 700);
   - optionally copies a Pushbullet token from another app's JSON config, when you run it as `SEED_PUSHBULLET_FROM=/path/to/config.json ./install.sh`. The token is never printed.
3. Set your PrintGuard address and time zone in `docker-compose.yml`, then start it with `docker compose up -d`. In Portainer, go to Stacks, then Add stack, paste `docker-compose.yml` and replace `./data` with an absolute path on the host.
4. Open `http://<host>:8011` and finish the setup. The UI has the tabs **Overview**, **Checks**, **Printers**, **Notifications** and **Settings**.
   - Under **Settings**, paste the Claude Code token (see below).
   - Under **Notifications**, check the Pushbullet token, choose when to be notified and press **Send test notification**.
   - Under **Overview**, press **Test AI on the current frame** on a printer while it prints.
5. For each printer, describe the camera view in **Notes for the AI** under **Printers**. For example, mention a logo on the build plate or strong reflections. This helps Claude ignore what is normal for that camera.

To update, run `./install.sh` again, then `docker compose up -d` (in Portainer: Update the stack, without re-pulling the image).

## Model preview (Bambu Lab printers)

Tree supports, support interfaces and thin features can look like spaghetti in a photo. To tell them apart, Claude also gets a drawing of what the printer has been told to build up to now:

1. When a print starts, the service downloads the print's sliced file from the printer. A Bambu Lab printer keeps the `.gcode.3mf` of every print in the root of its storage under the job's name and serves it over FTPS (port 990, user `bblp`, the printer's access code). This works in cloud mode too.
2. It reads the extrusion moves out of the gcode once per print. A 17 MB gcode takes well under a second on a laptop.
3. For each check it draws the moves printed up to the progress the printer reports, from two viewpoints: as the printer's camera sees it, and from above the front of the plate. In both:
   - parts in grey, supports in orange and a prime tower in purple;
   - the newest layers in red;
   - what is still to come, faintly behind.
4. The drawing and the slicer's own picture of the finished plate are passed to Claude with the camera photos.

Nothing is sliced on the server; the file on the printer is already sliced. To turn it on:

- Enter the printer's access code on its card under **Printers**. It is shown on the printer under its network settings.
- Check the camera under **Camera for the drawing** on the printer's card (see below).

### Camera for the drawing

The first view is drawn from where the printer's camera sits, so it lines up with the photos. Each printer card has a preset list:

- **Automatic** picks a preset from the printer model PrintGuard reports.
- **Bambu Lab H2D, H2S, H2C** was measured from photos of an H2C chamber camera.
- The other presets are estimates of where the stock camera sits: Bambu Lab X1, P1, P2, A1 and A1 mini; Prusa Core One, XL, MK4 and MINI; and generic front-left cameras.
- **Custom** lets you set the position, direction, field of view and lens distortion yourself, under **Camera position and lens**.

**The bed moves down during a print** tells the drawing whether the camera stays still while the print sinks with the bed. That is the case on printers whose bed moves in Z, such as the Bambu Lab X1, P1, P2 and H2 and the Prusa Core One and XL. Turn it off on bed slingers such as the Bambu Lab A1 and the Prusa MK4 and MINI, where the print head rises instead.

If the drawing does not line up with the photos, adjust the values and save. Drawings are made only for Bambu Lab printers so far, because the service needs to fetch the print's sliced file from the printer.

If anything fails, for example a wrong code, a file that can't be found or a print started from a USB stick, the check goes on with the photos only, and the card shows why.

## Signing in to Claude

On a computer where Claude Code is signed in to your subscription, run:

```bash
claude setup-token
```

It prints a long-lived token (`sk-ant-oat01-…`). Paste it into **Claude Code token** in the UI. You can also pass it as the `CLAUDE_CODE_OAUTH_TOKEN` environment variable of the container.

The service runs the unmodified Claude Code CLI with your own login, just as you would in a terminal. Each check is one short headless run:

- Claude gets only the Read tool, inside an empty folder that holds the photos.
- No MCP servers, slash commands or saved sessions are used.

Checks count toward your plan's usage limits like any other Claude use. The log in the UI shows each check's duration and an API-price estimate as a rough measure.

## Settings

Everything is set in the web UI and saved to `data/config.json`.

| Setting | Default | Meaning |
|---|---|---|
| Service enabled | on | When off, alerts are neither checked nor forwarded |
| PrintGuard address | `PRINTGUARD_URL` | Base URL of the PrintGuard hub |
| PrintGuard API token | none | Needed only once PrintGuard has API tokens (`read` scope) |
| While all printers are off, check whether one is switched on every | 10 min | Polling while every printer is off |
| While a printer is on, look for new alerts every | 60 s | Polling while a printer is on |
| Minimum time between AI checks of one printer | 3 min | The guard described above; 0 turns it off |
| Maximum AI checks per hour | 10 | What happens above this is set under Notifications |
| Claude model | `opus` | An alias (`opus`, `sonnet`, `haiku`) or a full model ID |
| Effort | `low` | Claude Code's `--effort` |
| Timeout | 180 s | A slower answer counts as a failed check |
| When Claude is unsure | check again | Check again a few minutes later and notify only if still unsure, notify at once, or only log it |
| When the hourly limit of AI checks is reached | wait | Wait for the next free check (at most an hour), send the alert unchecked, or only log it |
| When the AI check fails | send | Send the alert unchecked, try again up to 3 times first, or only log it |
| Ignore alerts at 0% | on | Skipped alerts use up no AI checks |
| Attach the photo | on | The latest frame, or the alert photo if there is none |
| Show Claude a drawing of the sliced print | on | Bambu Lab printers with an access code set on their card |
| Checks to keep in the log | 200 | Older checks and their photos are deleted |

Each printer also has an **AI check** switch: with it off, alerts are forwarded unchecked. It also has **Notes for the AI**, which are added to the prompt, the Bambu Lab access code and the camera for the drawing.

## Files

`data/` holds the following:

- `config.json`: settings and tokens, mode 600.
- `state.json`: the last alert seen, pending alerts and recent AI runs.
- `checks.json`: the log shown in the UI.
- `checks/`: the photos each check used.

## Security

- The UI has no login, like PrintGuard itself, so keep its port on your LAN.
- Tokens are never sent back to the browser. The UI only shows whether each one is set.
- Requests that change something must be JSON from the same origin, so another website cannot drive the API through your browser.
- The container runs as an unprivileged user.

## Development

```bash
python3 -m unittest discover -s tests -t .
DATA_DIR=./data PORT=8031 PRINTGUARD_URL=http://192.168.1.10:8010 python3 -m app
```

The service needs Python 3.12+ with numpy and Pillow (for the model preview) and the `claude` CLI on `PATH` for real checks.

## License

MIT, see [LICENSE](LICENSE). PrintGuard is a separate project by its own author; this service is not affiliated with it and only uses its REST API.
