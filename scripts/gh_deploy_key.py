"""Add a write-enabled deploy key (Osaka market-feed) to this repo via the GitHub API.

Usage: python scripts/gh_deploy_key.py <path-to-public-key>
The token comes from the local git credential helper and is never printed.
"""
import sys

from gh_deploy import OWNER, REPO, api, get_token


def main():
    pub = open(sys.argv[1], encoding="utf-8").read().strip()
    token = get_token()
    status, keys = api(token, "GET", f"/repos/{OWNER}/{REPO}/keys")
    for k in keys if isinstance(keys, list) else []:
        if k.get("key", "").split()[:2] == pub.split()[:2]:
            print("already exists:", k["id"], k["title"], "read_only=", k["read_only"])
            return
    status, body = api(token, "POST", f"/repos/{OWNER}/{REPO}/keys",
                       {"title": "osaka-market-feed (feed 分支, heatmap 資料)", "key": pub, "read_only": False})
    print("add deploy key:", status, body.get("id"), body.get("title") or body.get("message"), "read_only=", body.get("read_only"))


if __name__ == "__main__":
    main()
