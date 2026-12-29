"""The GitHub side: read failed job logs, push a proposal branch, open a draft PR or an issue."""
import base64

import httpx

from .agent import BRANCH_PREFIX
from .workspace import Workspace


class GitHub:
    def __init__(self, repo: str, main_branch: str, token: str, space: Workspace,
                 client: httpx.Client | None = None, remote: str | None = None):
        self._repo, self._main, self._space = repo, main_branch, space
        self._remote = remote or f"https://github.com/{repo}.git"
        self.main_ref = f"refs/rca/{main_branch}"
        self._http = client or httpx.Client(timeout=30)
        self._headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                         "X-GitHub-Api-Version": "2022-11-28"}
        # Passed through the environment: never on a command line, never in .git/config.
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        self._git_auth = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                          "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}"}

    def _call(self, method: str, path: str, **kwargs) -> httpx.Response:
        # On a redirect to another host httpx drops the Authorization header.
        response = self._http.request(method, f"https://api.github.com/repos/{self._repo}{path}",
                                      headers=self._headers, follow_redirects=method == "GET", **kwargs)
        response.raise_for_status()
        return response

    def sync(self) -> None:
        self._space.git("fetch", "--quiet", "--no-tags", self._remote,
                        f"+refs/heads/{self._main}:{self.main_ref}", env=self._git_auth)

    def failed_log(self, run_id: int) -> str:
        jobs = self._call("GET", f"/actions/runs/{run_id}/jobs", params={"filter": "latest", "per_page": 100})
        failed = [j for j in jobs.json()["jobs"] if j["conclusion"] == "failure"][:3]
        return "\n\n".join(f"job {j['name']}\n{self._call('GET', f'/actions/jobs/{j['id']}/logs').text[-30_000:]}"
                           for j in failed)

    def propose(self, branch: str, commit: str, title: str, body: str) -> str:
        if not branch.startswith(BRANCH_PREFIX) or branch == self._main:
            raise PermissionError(f"refusing to push to {branch!r}")
        # No force: an existing branch is never overwritten.
        self._space.git("push", "--quiet", self._remote, f"{commit}:refs/heads/{branch}", env=self._git_auth)
        return self._call("POST", "/pulls", json={"title": title, "body": body, "head": branch,
                                                  "base": self._main, "draft": True}).json()["html_url"]

    def call_human(self, title: str, body: str) -> str:
        return self._call("POST", "/issues", json={"title": title, "body": body}).json()["html_url"]
