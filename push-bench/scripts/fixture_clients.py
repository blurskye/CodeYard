"""Client isolation for disposable development and test fixtures."""

import base64
import os
import urllib.request


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def local_opener(*handlers):
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect(), *handlers)


def git_environment(author=None, *, authorization=None, local=False):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
               GIT_ASKPASS="/bin/false")
    if author:
        name, email = author
        env.update(GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email,
                   GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=email)
    options = []
    if authorization:
        name, token = authorization
        auth = base64.b64encode(f"{name}:{token}".encode()).decode()
        options.extend([("http.extraHeader", "Authorization: Basic " + auth),
                        ("http.followRedirects", "false")])
    if local:
        options.append(("http.proxy", ""))
    env["GIT_CONFIG_COUNT"] = str(len(options))
    for index, (key, value) in enumerate(options):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env
