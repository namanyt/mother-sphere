#!/usr/bin/env python3
"""A toy 'harness' for trying the bridge without an LLM (or for tests).

Use it with the custom harness template, e.g.:

    python3 sphere_bridge.py --system demo --harness custom \
        --command-json '["python3","examples/echo_agent.py","--prompt","{prompt}"]'

It prints a reply that mentions the last line of the prompt and how much context it received, so
you can watch thread continuity (the replayed transcript grows the char count on follow-ups).
"""
import sys


def main() -> int:
    argv = sys.argv[1:]
    if "--prompt" in argv:
        prompt = argv[argv.index("--prompt") + 1]
    else:
        prompt = sys.stdin.read()
    lines = [ln for ln in prompt.splitlines() if ln.strip()]
    last = lines[-1] if lines else ""
    sys.stdout.write(f"echo-agent: got {len(prompt)} chars; last line: {last[:200]}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
