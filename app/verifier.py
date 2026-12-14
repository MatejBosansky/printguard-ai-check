"""Asks Claude, through the Claude Code CLI signed in with the user's own subscription, whether photos show a failed print.

Each check runs ``claude -p`` once in an empty temporary folder that holds
only the photos. Claude may use the Read tool and nothing else, has no MCP
servers, slash commands or saved session, and must answer in a fixed JSON
shape.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass
from typing import Any, Callable, Sequence

VERDICTS = ("failure", "ok", "unsure")

SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": list(VERDICTS)},
        "confidence": {"type": "number"},
        "reason": {"type": "string"},
    },
    "required": ["verdict", "confidence", "reason"],
    "additionalProperties": False,
}

CRITERIA = """Read every photo, then decide whether the print needs attention now:
- failure: clear signs of a failed print: tangled or loose filament strands ("spaghetti"), a part
  that is detached, moved or knocked over, a large blob of plastic on the nozzle, severe warping
  that lifts the part off the plate, or debris dragged across the plate.
- ok: the print, or an empty plate, looks normal. Normal things include the toolhead and nozzle,
  reflections, texture and logos on the plate, flat first layers, several parts on the plate,
  supports, and purge waste.
- unsure: you cannot tell from these photos.

When there are two photos, base the verdict on the latest one and use the alert photo to see what
the detector reacted to and whether things got worse. Give a short reason, one or two sentences,
that names what you see. Set confidence between 0 and 1."""


DRAWING = """The drawing in ./expected.jpg comes from the sliced print file. It shows what the printer
has been told to build up to now: the parts, any support structures and, faintly, what is still to
come. Tree supports have thin trunks and branches that can look like loose strands in a photo, and
support interface layers can look messy; where the drawing shows supports, such structures are
expected and are not spaghetti. Use the drawing to decide whether what you see belongs to the print.
A failure is something the drawing does not explain: filament tangled or hanging where the drawing
shows nothing, a part that is missing, moved or broken, or a blob on the nozzle. The drawing's
viewpoint and colours differ from the camera's."""


@dataclass
class Photo:
    """A photo handed to Claude as ``./<name>.jpg``."""

    name: str
    jpeg: bytes
    caption: str


@dataclass
class Verdict:
    """Claude's answer, or the error that prevented one."""

    verdict: str | None = None
    confidence: float | None = None
    reason: str = ""
    error: str | None = None
    cost_usd: float | None = None
    duration_s: float = 0.0
    model: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_prompt(
    photos: Sequence[Photo],
    *,
    printer: str,
    job: str | None = None,
    progress: float | None = None,
    notes: str = "",
    alert_score: float | None = None,
    test: bool = False,
) -> str:
    """Writes the prompt for one check."""
    lines = ["You are checking a 3D print for failure, using photos from a camera that watches the printer.", ""]
    lines.append(f"Printer: {printer}.")
    if job:
        lines.append(f"Job: {job}.")
    if isinstance(progress, (int, float)):
        lines.append(f"Progress: {progress:.0f}%.")
    if notes.strip():
        lines += ["", "About this camera view:", notes.strip()]
    lines.append("")
    if test:
        lines.append("This is a test run that the user started by hand, not an alert. Judge the photo the same way.")
    else:
        score = f" (score {alert_score:.2f})" if isinstance(alert_score, (int, float)) else ""
        lines.append(
            f"An automatic detector (PrintGuard) flagged a possible print failure{score}. That detector "
            "produces many false alarms, so judge only from what you see in the photos."
        )
    lines += ["", "Pictures in the current folder:"]
    lines += [f"- ./{photo.name}.jpg: {photo.caption}" for photo in photos]
    lines += ["", CRITERIA]
    if any(photo.name == "expected" for photo in photos):
        lines += ["", DRAWING]
    return "\n".join(lines)


def parse_output(stdout: str, stderr: str, returncode: int, duration_s: float) -> Verdict:
    """Turns the JSON that ``claude -p --output-format json`` prints into a Verdict."""
    try:
        out = json.loads(stdout)
    except ValueError:
        text = (stderr or stdout or "").strip()[-300:] or f"exit code {returncode}"
        return Verdict(error=f"Claude Code failed: {text}", duration_s=duration_s)
    if not isinstance(out, dict):
        return Verdict(error="Claude Code printed an unexpected answer", duration_s=duration_s)
    cost = out.get("total_cost_usd")
    base: dict[str, Any] = {
        "cost_usd": float(cost) if isinstance(cost, (int, float)) else None,
        "duration_s": duration_s,
        "model": _main_model(out.get("modelUsage")),
    }
    if out.get("is_error") or out.get("subtype") not in (None, "success"):
        message = out.get("result") or out.get("subtype") or "unknown error"
        return Verdict(error=f"Claude Code error: {str(message)[:300]}", **base)
    data = out.get("structured_output")
    if not isinstance(data, dict):
        try:
            data = json.loads(out.get("result") or "")
        except (TypeError, ValueError):
            data = None
    if not isinstance(data, dict):
        return Verdict(error="Claude gave no verdict", **base)
    verdict = data.get("verdict")
    if verdict not in VERDICTS:
        return Verdict(error=f"Claude gave an unknown verdict {verdict!r}", **base)
    confidence = data.get("confidence")
    if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
        confidence = float(confidence) / 100 if 1 < confidence <= 100 else float(confidence)
        confidence = min(max(confidence, 0.0), 1.0)
    else:
        confidence = None
    reason = str(data.get("reason") or "").strip()[:500]
    return Verdict(verdict=verdict, confidence=confidence, reason=reason, **base)


def _main_model(usage: Any) -> str | None:
    if not isinstance(usage, dict) or not usage:
        return None
    return max(usage, key=lambda name: (usage[name] or {}).get("costUSD", 0) if isinstance(usage[name], dict) else 0)


class ClaudeVerifier:
    """Runs one headless Claude Code call per check."""

    def __init__(self, binary: str = "claude", runner: Callable[..., Any] = subprocess.run) -> None:
        self.binary = binary
        self._run = runner

    def check(
        self,
        photos: Sequence[Photo],
        prompt: str,
        *,
        model: str,
        effort: str,
        timeout_s: int,
        oauth_token: str = "",
    ) -> Verdict:
        work = tempfile.mkdtemp(prefix="aicheck-")
        started = time.monotonic()
        try:
            for photo in photos:
                with open(os.path.join(work, f"{photo.name}.jpg"), "wb") as fh:
                    fh.write(photo.jpeg)
            env = {key: value for key, value in os.environ.items() if key != "CLAUDECODE"}
            oauth_token = "".join(oauth_token.split())
            if oauth_token:
                env["CLAUDE_CODE_OAUTH_TOKEN"] = oauth_token
                env.pop("ANTHROPIC_API_KEY", None)
            command = [
                self.binary, "-p", prompt,
                "--model", model,
                "--effort", effort,
                "--setting-sources", "project",
                "--strict-mcp-config",
                "--disable-slash-commands",
                "--no-session-persistence",
                "--permission-mode", "dontAsk",
                "--max-turns", "6",
                "--output-format", "json",
                "--json-schema", json.dumps(SCHEMA),
                "--allowedTools", "Read",
                "--tools", "Read",
            ]
            try:
                proc = self._run(command, cwd=work, env=env, capture_output=True, text=True, timeout=timeout_s)
            except subprocess.TimeoutExpired:
                return Verdict(error=f"Claude did not answer within {timeout_s} s", duration_s=round(time.monotonic() - started, 1))
            except FileNotFoundError:
                return Verdict(error=f"Claude Code is not installed ({self.binary} not found)")
            verdict = parse_output(proc.stdout, proc.stderr, proc.returncode, round(time.monotonic() - started, 1))
            if verdict.error and "Not logged in" in verdict.error:
                verdict.error += " (paste a token from claude setup-token in Settings, AI)"
            return verdict
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def version(self) -> str | None:
        """The installed Claude Code version, or None."""
        try:
            proc = self._run([self.binary, "--version"], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return (proc.stdout or "").strip() or None
