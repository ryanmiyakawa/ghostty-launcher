#!/usr/bin/env python3
"""Claude Code UserPromptSubmit hook for the server: when a prompt mentions a
path under the home folder that doesn't exist here (e.g. a file dragged in from
the laptop's Finder), fetch it from the laptop with `lpull` before Claude reads
the prompt. Always exits 0, so it can never block a prompt."""
import json, os, re, shutil, subprocess, sys

HOME = os.path.expanduser("~")
LPULL = shutil.which("lpull") or os.path.join(HOME, ".local/bin/lpull")
# Absolute home paths or ~/ paths; Ghostty escapes spaces etc. with backslashes.
PAT = re.compile(r"(?:'(%s/[^']+)'|\"(%s/[^\"]+)\"|((?:%s|~)/(?:\\.|[^\s'\"])+))"
                 % ((re.escape(HOME),) * 3))

def candidates(text):
    for m in PAT.finditer(text):
        p = next(g for g in m.groups() if g)
        p = re.sub(r"\\(.)", r"\1", p)
        if p.startswith("~/"):
            p = HOME + p[1:]
        yield p
        stripped = p.rstrip(".,;:)!?")
        if stripped != p:
            yield stripped

def main():
    try:
        prompt = json.load(sys.stdin).get("prompt", "")
    except Exception:
        return
    seen, pulled, failed = set(), [], []
    for p in candidates(prompt):
        if p in seen or os.path.exists(p):
            seen.add(p)
            continue
        seen.add(p)
        try:
            r = subprocess.run([LPULL, p], capture_output=True, text=True, timeout=120,
                               env=dict(os.environ, LPULL_FILES_ONLY="1", LPULL_MAX_MB="200"))
        except Exception as e:
            failed.append((p, str(e)))
            continue
        if r.returncode == 0:
            pulled.append(p)
        elif "not found" not in r.stderr:
            failed.append((p, r.stderr.strip()))
    if pulled:
        print("Copied from the user's laptop to the same path on this machine: "
              + ", ".join(pulled))
    for p, err in failed:
        print(f"Could not fetch {p} from the laptop: {err}")

main()
