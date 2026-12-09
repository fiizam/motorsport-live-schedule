"""Publish the daily WIB quota or a separate two-commit manual request."""
import base64
import json
import os
from pathlib import Path
import random
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

WIB = timezone(timedelta(hours=7))
REPOS = (
    "motorsport-live-schedule", "samurai-analytics", "ChronoStream",
    "dashboard-desa", "seafarer-logistic-company",
)


def daily_target(day):
    # A reproducible draw per WIB day, excluding yesterday's draw.
    rng = random.Random("ngobsai-daily-quota-v1")
    target = 0
    for _ in range((day - date(2020, 1, 1)).days + 1):
        target = rng.choice([n for n in range(2, 13) if n != target])
    return target


def git(directory, env, *args, check=True):
    return subprocess.run(
        ["git", *args], cwd=directory, env=env, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=check,
    )


def calendar_allows(day):
    site = "https://fii-ai-cloud-bot.vercel.app"
    oidc_url = os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"]
    separator = "&" if "?" in oidc_url else "?"
    req = urllib.request.Request(
        oidc_url + separator + urllib.parse.urlencode({"audience": site + "/streak"}),
        headers={"Authorization": "Bearer " + os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]})
    with urllib.request.urlopen(req, timeout=12) as response:
        identity = json.load(response)["value"]
    req = urllib.request.Request(site + "/api/webhook?action=streak-policy", data=b"{}",
                                 headers={"Authorization": "Bearer " + identity,
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as response:
        state = json.load(response)
    if state.get("date") != day.isoformat() or type(state.get("off")) is not bool:
        raise RuntimeError("Invalid or expired WIB schedule. No commits published.")
    if state["off"]:
        print(f"Auto-streak libur pada {day} WIB: {state['reason']}")
        return False
    return True


def publish(directory, env, day, run_id, manual):
    timestamp = datetime.now(WIB).isoformat(timespec="seconds")
    env = dict(env, GIT_AUTHOR_DATE=timestamp, GIT_COMMITTER_DATE=timestamp)
    target = 2 if manual else daily_target(day)
    group = f"manual/{run_id}" if manual else f"auto/{day}"
    marker = f"NgobsAI-Streak: {group}"
    for attempt in range(6):
        git(directory, env, "fetch", "--quiet", "origin", "refs/heads/main")
        base = git(directory, env, "rev-parse", "FETCH_HEAD").stdout.strip()
        count = int(git(directory, env, "rev-list", "--count", f"--grep=^{marker}$", base).stdout)
        remaining = target - count
        if remaining <= 0:
            return 0, target

        git(directory, env, "checkout", "--quiet", "--detach", base)
        readme = directory / "README.md"
        original = readme.read_bytes()
        for step in range(1, remaining + 1):
            index = count + step
            if step == remaining:
                readme.write_bytes(original)
            else:
                note = f"\n<!-- NgobsAI streak {group} {index}/{target} -->\n"
                readme.write_bytes(original + note.encode("ascii"))
            git(directory, env, "add", "--", "README.md")
            # A one-commit remainder can preserve the exact original tree, too.
            git(directory, env, "commit", "--quiet", "--allow-empty", "-m",
                f"chore(streak): {group} {index}/{target} [skip ci]", "-m",
                f"{marker}\nNgobsAI-Run: {run_id}")

        # Publish the complete batch in one fast-forward. If another job or a
        # human pushed first, recompute the remainder on the updated branch.
        git(directory, env, "diff", "--quiet", base, "HEAD")
        if not manual and not calendar_allows(day):
            return 0, target
        push = git(directory, env, "push", "--porcelain", "origin", "HEAD:refs/heads/main", check=False)
        if push.returncode == 0:
            unchanged = any(line.startswith("=\t") for line in push.stdout.splitlines())
            return (0 if unchanged else remaining), target
        git(directory, env, "fetch", "--quiet", "origin", "refs/heads/main")
        remote = git(directory, env, "rev-parse", "FETCH_HEAD").stdout.strip()
        if remote == base:
            raise RuntimeError("Push failed; check branch permissions and repository rules.")
        if git(directory, env, "merge-base", "--is-ancestor", "HEAD", remote, check=False).returncode == 0:
            return remaining, target
        time.sleep(min(2 ** attempt, 8))
    raise RuntimeError("Branch kept changing. Retry this workflow run.")


def run_day(token, run_id):
    # Actions keeps the same creation time and run ID when a run is retried.
    url = f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{run_id}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=15) as response:
        created = json.load(response)["created_at"]
    return datetime.fromisoformat(created.replace("Z", "+00:00")).astimezone(WIB).date()


def notify(message):
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=json.dumps({"chat_id": chat, "text": message}).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=12):
            pass
    except OSError as exc:
        print(f"Telegram notification failed ({type(exc).__name__}).")


def main():
    token = os.environ["GH_TOKEN"].strip()
    run_id = os.environ["GITHUB_RUN_ID"]
    if not token or not run_id.isdecimal():
        raise ValueError("Missing PAT_TOKEN or invalid GitHub Actions run ID.")
    manual = os.getenv("FORCE_RUN", "false").lower() == "true"
    day = run_day(token, run_id)
    if not manual and day != datetime.now(WIB).date():
        print(f"Scheduled run for {day} WIB has expired.")
        return
    if not manual and not calendar_allows(day):
        return
    # Earlier runs on the rollout day used unlabelled commits and cannot be
    # reliably split into automatic and manual activity retroactively.
    if not manual and day == date(2026, 12, 10):
        print("Daily quota starts with the next complete WIB day (2026-12-11).")
        return
    repo = REPOS[int(day.strftime("%Y%m%d")) % len(REPOS)]
    owner = os.environ["GITHUB_USERNAME"]
    auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    env = dict(os.environ, TZ="Asia/Jakarta", GIT_TERMINAL_PROMPT="0",
               GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
               GIT_CONFIG_VALUE_0=f"Authorization: Basic {auth}")
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        git(directory, env, "init", "--quiet")
        git(directory, env, "remote", "add", "origin", f"https://github.com/{owner}/{repo}.git")
        added, target = publish(directory, env, day, run_id, manual)
    mode = "manual" if manual else "otomatis"
    print(f"{day} WIB | {repo} | {mode} | target {target} | commit dikirim {added}")
    if added:
        message = f"{repo}: {added} commit {mode} berhasil dikirim."
        if not manual:
            message += f" Target otomatis {day} WIB tercapai ({target}/{target})."
        notify(message)


if __name__ == "__main__":
    main()
