"""uv run python -m tools.progpoint_editor UWU [--port N] [--no-browser] [--budget N] [--ignore-bot-budget]

Opens prog_points/UWU.json in a local editor (http://127.0.0.1:<port>/). Pulls are cached in .cache/progpoint-editor/.
FFLogs credentials (FFLOGS_CLIENT_ID / FFLOGS_CLIENT_SECRET) come from .env, the same client the bot uses."""
import argparse
import os
import sys
import webbrowser
from pathlib import Path

from bot import fflogs_api

from . import logs, server

ROOT = Path(__file__).resolve().parent.parent.parent


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m tools.progpoint_editor", description=__doc__.split("\n\n")[1])
    ap.add_argument("short", help="the prog point file's short name, e.g. UWU for prog_points/UWU.json")
    ap.add_argument("--port", type=int, default=0, help="port to listen on (default: a free one)")
    ap.add_argument("--no-browser", action="store_true", help="do not open the browser")
    ap.add_argument("--budget", type=float, default=600, help="FFLogs points the editor may spend per hour (600)")
    ap.add_argument("--ignore-bot-budget", action="store_true",
                    help="ignore the editor budget and the share kept for the bot; stop only when FFLogs refuses")
    args = ap.parse_args(argv)

    points = ROOT / "prog_points" / f"{args.short}.json"
    if not points.is_file():
        sys.exit(f"No {points.relative_to(ROOT)}. Known: "
                 + ", ".join(sorted(p.stem for p in (ROOT / "prog_points").glob("*.json"))))
    os.chdir(ROOT)
    fflogs_api._load_env()
    cid, secret = os.environ.get("FFLOGS_CLIENT_ID"), os.environ.get("FFLOGS_CLIENT_SECRET")
    if not cid or not secret:
        sys.exit("FFLOGS_CLIENT_ID and FFLOGS_CLIENT_SECRET must be set (in .env).")
    budget = logs.Budget(limit=args.budget, ignore_bot=args.ignore_bot_budget)
    app = server.App(args.short, points, logs.Cache(ROOT / ".cache" / "progpoint-editor", args.short),
                     logs.MeteredClient(fflogs_api.Client(cid, secret), budget), budget)
    srv = server.make_server(app, args.port)
    url = f"http://127.0.0.1:{srv.server_address[1]}/"
    print(f"Prog point editor for {args.short}: {url}  ({len(app.pulls)} cached pulls; Ctrl+C to stop)")
    if args.ignore_bot_budget:
        print("Warning: --ignore-bot-budget is on; the bot may run out of FFLogs points this hour.")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
