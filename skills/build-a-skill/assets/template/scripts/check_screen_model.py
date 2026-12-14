"""Resolve the local DeepSeek alias and compare it to Tessl's default before screening."""

import json
import os
import re
import subprocess
import sys
import urllib.request
from datetime import date

DOCS = "https://api-docs.deepseek.com"
VERSION = re.compile(r"(deepseek-v\d+(?:\.\d+)*-flash)-(\d{4})")


def fetch(path):
    request = urllib.request.Request(DOCS + path, headers={"Cache-Control": "no-cache"})
    with urllib.request.urlopen(request, timeout=15) as response:
        return response.read().decode("utf-8")


def default_solver():
    return subprocess.run(
        ["tessl", "eval", "run", "--list-agents"],
        check=True, stdout=subprocess.PIPE, text=True, timeout=30,
    ).stdout


def model_pair(agents, pricing):
    defaults = re.findall(r"^\s*--agent (\S+) --model (\S+) \(default\)\s*$", agents, re.M)
    if len(defaults) != 1 or defaults[0][0] != "claude":
        raise ValueError("Cannot identify a unique Claude Code default in Tessl's agent list.")
    hosted = defaults[0][1]
    # Read the alias definition, since the table also lists other versions and legacy names.
    text = re.sub(r"<[^>]*>", "", pricing)
    intro = "Use deepseek-flash as the model name."
    alias = re.match(
        r" It is now served by ([\w.-]+), and the calling method remains unchanged\.",
        text.partition(intro)[2],
    )
    if text.count(intro) != 1 or not alias:
        raise ValueError("Cannot resolve deepseek-flash on DeepSeek's pricing page.")
    local = alias[1].lower()
    if not VERSION.fullmatch(hosted) or not VERSION.fullmatch(local):
        raise ValueError(f"Expected dated DeepSeek Flash revisions. Tessl lists {hosted}, DeepSeek lists {local}.")
    return hosted, local


def release_date(model, updates):
    # The version suffix has no year. Use dated headings to handle a January rollout.
    current = None
    dates = []
    for tag, title in re.findall(r"<(h[23])\b[^>]*>([^<]+)", updates):
        if tag == "h2":
            current = title.removeprefix("Date: ")
        elif title.lower() == f"{model} update" and current:
            dates.append(date.fromisoformat(current))
    if len(dates) != 1 or not model.endswith(dates[0].strftime("%m%d")):
        raise ValueError(f"Cannot verify the release date of {model} in DeepSeek's change log.")
    return dates[0]


def check(allow_newer):
    hosted, local = model_pair(default_solver(), fetch("/quick_start/pricing/"))
    status = "matched"
    if local != hosted:
        mismatch = f"Tessl uses {hosted}. DeepSeek lists {local} for deepseek-flash."
        if VERSION.fullmatch(hosted)[1] != VERSION.fullmatch(local)[1]:
            raise ValueError(mismatch + " The model families differ.")
        updates = fetch("/updates/")
        if release_date(local, updates) <= release_date(hosted, updates):
            raise ValueError(mismatch + " The local revision is older.")
        if not allow_newer:
            raise ValueError(mismatch + " Set LOCAL_SCREEN_ALLOW_NEWER=1 only with approval for approximate screening.")
        print("Warning: " + mismatch + " Local scores are approximate.", file=sys.stderr)
        status = "approximate"
    return {"tessl": hosted, "deepseek": local, "status": status}


if __name__ == "__main__":
    try:
        print(json.dumps(check(os.environ.get("LOCAL_SCREEN_ALLOW_NEWER") == "1")))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"Local screen stopped. {error}")
