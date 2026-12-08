"""Human-operated SSH command entry point; never invokes an LLM or MCP client."""
import argparse
import asyncio
from pathlib import Path
import sys

from .bridge import Bridge
from .config import BridgeError, Settings


async def execute(bridge, command, *, cluster="scnet", workdir=".", environment=None):
    if not command.strip() or len(command) > 8192 or "\0" in command:
        raise BridgeError("Command is empty, contains NUL, or exceeds 8192 characters")
    from .environments import setup_shell
    chosen = bridge.cluster(cluster)
    setup = setup_shell(bridge.environment(environment, cluster)) if environment else ""
    script = (bridge.preamble(chosen) + bridge.guard(workdir, kind="directory")
              + 'cd -- "$target"\n' + setup + command + "\n")
    # Keep the remote exit status, including failures, for terminal callers.
    return await bridge.ssh.run(chosen, script)


def display(result):
    sys.stdout.write(result.stdout)
    sys.stderr.write(result.stderr)
    if result.truncated:
        print("scnet: output truncated at configured limit", file=sys.stderr)
    return result.returncode


def main(argv=None):
    parser = argparse.ArgumentParser(description="Execute Bash on SCNet directly, without AI")
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--cluster", default="scnet")
    parser.add_argument("--workdir", default=".")
    parser.add_argument("--environment")
    parser.add_argument("-c", "--command", help="Exact remote Bash command; quote it in the local shell")
    args = parser.parse_args(argv)
    try:
        bridge = Bridge(Settings.load(args.config))
        options = dict(cluster=args.cluster, workdir=args.workdir, environment=args.environment)
        if args.command is not None:
            return display(asyncio.run(execute(bridge, args.command, **options)))
        print("SCNet direct mode (no AI). /exit quits; /help shows help.")
        print("Each line starts a fresh SSH session; cd/export do not persist. Use --workdir for a fixed directory.")
        while True:
            try:
                command = input(f"scnet[{args.cluster}]> ")
            except EOFError:
                return 0
            if command.strip() == "/exit":
                return 0
            if command.strip() == "/help":
                print("Enter remote Bash, e.g. pwd or squeue -u \"$USER\". /exit quits. No automatic retries.")
                continue
            if not command.strip():
                continue
            try:
                code = display(asyncio.run(execute(bridge, command, **options)))
                if code:
                    print(f"scnet: remote exit {code}", file=sys.stderr)
            except (BridgeError, OSError) as exc:
                print(f"scnet: {exc}", file=sys.stderr)
    except (BridgeError, OSError) as exc:
        print(f"scnet: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nscnet: interrupted; remote command may still be running. Check before retrying.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
