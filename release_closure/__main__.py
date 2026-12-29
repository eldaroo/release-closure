"""python -m release_closure serve|log --config config.toml"""
import argparse
import json
import logging
import os
import queue
import threading

from .agent import Agent
from .config import load
from .github import GitHub
from .ledger import Ledger
from .model import ClaudeModel
from .webhook import create_app
from .workspace import Workspace


def work(agent: Agent, jobs: "queue.Queue[tuple[str, int]]") -> None:
    while True:
        sha, run_id = jobs.get()
        try:
            logging.info("%s: %s", sha[:8], agent.handle(sha, run_id))
        except Exception:
            logging.exception("could not finish %s; it is retried on the next start", sha[:8])
        finally:
            jobs.task_done()


def main() -> None:
    parser = argparse.ArgumentParser(prog="release_closure")
    parser.add_argument("command", choices=["serve", "log"])
    parser.add_argument("--config", default="config.toml")
    args = parser.parse_args()
    settings = load(args.config)
    ledger = Ledger(settings.state_db)
    if args.command == "log":
        for entry in ledger.entries():
            print(json.dumps(entry))
        return

    import uvicorn
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    webhook_secret, token = os.environ["RCA_WEBHOOK_SECRET"], os.environ["RCA_GITHUB_TOKEN"]
    hub = GitHub(settings.repo, settings.main_branch, token, Workspace(settings.clone_path))
    agent = Agent(settings, hub, ClaudeModel(settings.model), ledger,
                  secrets=(webhook_secret, token, os.environ["ANTHROPIC_API_KEY"]))
    jobs: queue.Queue[tuple[str, int]] = queue.Queue()
    app = create_app(settings, webhook_secret, ledger, lambda sha, run_id: jobs.put((sha, run_id)))
    for job in ledger.unfinished():
        jobs.put(job)
    threading.Thread(target=work, args=(agent, jobs), daemon=True).start()
    uvicorn.run(app, host=settings.host, port=settings.port)


if __name__ == "__main__":
    main()
