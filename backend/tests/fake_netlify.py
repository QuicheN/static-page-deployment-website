"""An in-memory stand-in for the parts of Netlify's REST API the adapter uses.

It follows the documented behaviour (https://open-api.netlify.com): file-digest deploys that
report which files they still need, drafts that are not published until restored, and sites that
can be addressed by id or by `name.netlify.app`.
"""

import hashlib
import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx

TOKEN = "nfp_" + "t" * 36


@dataclass
class FakeDeploy:
    id: str
    site_id: str
    title: str
    draft: bool
    files: dict[str, str]  # path -> sha1 that was declared
    required: set[str]
    uploaded: dict[str, bytes] = field(default_factory=dict)  # path -> content
    polls: int = 0
    forced_state: str | None = None
    error_message: str | None = None


@dataclass
class FakeSite:
    id: str
    name: str
    published: str | None = None
    known_hashes: set[str] = field(default_factory=set)
    blobs: dict[str, bytes] = field(default_factory=dict)  # sha1 -> content


class FakeNetlify:
    def __init__(self, token: str = TOKEN, polls_until_ready: int = 1) -> None:
        self.token = token
        self.polls_until_ready = polls_until_ready
        self.sites: dict[str, FakeSite] = {}
        self.deploys: dict[str, FakeDeploy] = {}
        self.taken_names: set[str] = set()  # names owned by other accounts
        self.requests: list[tuple[str, str]] = []  # (method, path)
        self.failures: list[tuple[str, str, httpx.Response]] = []  # (method, regex, response)

    # ---- plumbing -------------------------------------------------------------------------

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def fail(self, method: str, path_regex: str, response: httpx.Response, times: int = 1) -> None:
        self.failures.extend([(method, path_regex, response)] * times)

    def count(self, method: str, path_regex: str) -> int:
        return sum(1 for m, p in self.requests if m == method and re.search(path_regex, p))

    def deploy_files(self, deploy_id: str) -> dict[str, bytes]:
        """Every file of a deploy as a browser would get it, including ones Netlify already had."""
        deploy = self.deploys[deploy_id]
        blobs = self.sites[deploy.site_id].blobs
        return {path: blobs[sha] for path, sha in deploy.files.items()} or dict(deploy.uploaded)

    def site_by_name(self, name: str) -> FakeSite:
        return next(s for s in self.sites.values() if s.name == name)

    def add_site(self, name: str, published_files: dict[str, bytes] | None = None) -> FakeSite:
        site = FakeSite(id=uuid.uuid4().hex, name=name)
        self.sites[site.id] = site
        if published_files is not None:
            deploy = self._make_deploy(site, "earlier", False, {})
            deploy.uploaded = dict(published_files)
            site.published = deploy.id
        return site

    def _make_deploy(
        self, site: FakeSite, title: str, draft: bool, files: dict[str, str]
    ) -> FakeDeploy:
        required = {sha for sha in files.values() if sha not in site.known_hashes}
        deploy = FakeDeploy(uuid.uuid4().hex, site.id, title, draft, files, required)
        self.deploys[deploy.id] = deploy
        return deploy

    # ---- request handling -----------------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1")
        method = request.method
        self.requests.append((method, path))
        if request.headers.get("authorization") != f"Bearer {self.token}":
            return httpx.Response(401, json={"code": 401, "message": "Access Denied"})
        for i, (m, rx, response) in enumerate(self.failures):
            if m == method and re.search(rx, path):
                del self.failures[i]
                return response
        for pattern, fn in self._routes():
            if (match := re.fullmatch(pattern[1], path)) and pattern[0] == method:
                return fn(request, *match.groups())
        return httpx.Response(404, json={"code": 404, "message": "Not Found"})

    def _routes(self) -> list[tuple[tuple[str, str], Any]]:
        return [
            (("GET", r"/user"), self._user),
            (("POST", r"/sites"), self._create_site),
            (("GET", r"/sites/([^/]+)"), self._get_site),
            (("GET", r"/sites/([^/]+)/deploys"), self._list_deploys),
            (("POST", r"/sites/([^/]+)/deploys"), self._create_deploy),
            (("POST", r"/sites/([^/]+)/deploys/([^/]+)/restore"), self._restore),
            (("GET", r"/deploys/([^/]+)"), self._get_deploy),
            (("PUT", r"/deploys/([^/]+)/files/(.+)"), self._put_file),
        ]

    def _find_site(self, ref: str) -> FakeSite | None:
        if ref in self.sites:
            return self.sites[ref]
        name = ref.removesuffix(".netlify.app")
        return next((s for s in self.sites.values() if s.name == name), None)

    def _site_json(self, site: FakeSite) -> dict[str, Any]:
        return {
            "id": site.id,
            "name": site.name,
            "url": f"http://{site.name}.netlify.app",
            "ssl_url": f"https://{site.name}.netlify.app",
            "published_deploy": {"id": site.published} if site.published else None,
        }

    def _deploy_json(self, d: FakeDeploy) -> dict[str, Any]:
        site = self.sites[d.site_id]
        if d.forced_state:
            state = d.forced_state
        elif d.required - {hashlib.sha1(c).hexdigest() for c in d.uploaded.values()}:
            state = "uploading"
        else:
            state = "ready" if d.polls >= self.polls_until_ready else "processing"
        body = {
            "id": d.id,
            "state": state,
            "title": d.title,
            "required": sorted(d.required),
            "deploy_ssl_url": f"https://{d.id}--{site.name}.netlify.app",
        }
        if d.error_message:
            body["error_message"] = d.error_message
        return body

    def _user(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "u1", "full_name": "Test User", "email": "t@x.test"})

    def _create_site(self, request: httpx.Request) -> httpx.Response:
        name = json.loads(request.content)["name"]
        if name in self.taken_names or any(s.name == name for s in self.sites.values()):
            return httpx.Response(422, json={"code": 422, "message": "Subdomain not unique"})
        site = self.add_site(name)
        return httpx.Response(201, json=self._site_json(site))

    def _get_site(self, request: httpx.Request, ref: str) -> httpx.Response:
        site = self._find_site(ref)
        if site is None:
            return httpx.Response(404, json={"code": 404, "message": "Not Found"})
        return httpx.Response(200, json=self._site_json(site))

    def _list_deploys(self, request: httpx.Request, site_id: str) -> httpx.Response:
        found = [d for d in self.deploys.values() if d.site_id == site_id]
        if request.url.params.get("deploy-previews") == "true":
            # Observed on the real Netlify: this filter hides our draft deploys (the list came
            # back empty for a site that had one). Keep the fake honest about that.
            found = [d for d in found if not d.draft]
        return httpx.Response(200, json=[self._deploy_json(d) for d in reversed(found)])

    def _create_deploy(self, request: httpx.Request, site_id: str) -> httpx.Response:
        site = self.sites[site_id]
        body = json.loads(request.content)
        title = request.url.params.get("title", "")
        deploy = self._make_deploy(site, title, bool(body.get("draft")), body["files"])
        if not body.get("draft"):
            site.published = deploy.id
        return httpx.Response(200, json=self._deploy_json(deploy))

    def _put_file(self, request: httpx.Request, deploy_id: str, path: str) -> httpx.Response:
        deploy = self.deploys[deploy_id]
        key = "/" + path
        declared = deploy.files.get(key)
        sha = hashlib.sha1(request.content).hexdigest()
        if declared is None or sha != declared or sha not in deploy.required:
            return httpx.Response(422, json={"code": 422, "message": "unexpected file"})
        deploy.uploaded[key] = request.content
        self.sites[deploy.site_id].known_hashes.add(sha)
        self.sites[deploy.site_id].blobs[sha] = request.content
        return httpx.Response(200, json={})

    def _get_deploy(self, request: httpx.Request, deploy_id: str) -> httpx.Response:
        deploy = self.deploys[deploy_id]
        deploy.polls += 1
        return httpx.Response(200, json=self._deploy_json(deploy))

    def _restore(self, request: httpx.Request, site_id: str, deploy_id: str) -> httpx.Response:
        self.sites[site_id].published = deploy_id
        return httpx.Response(201, json=self._deploy_json(self.deploys[deploy_id]))
