#!/usr/bin/env python3
"""ビルド成果物 (uf2) を GitHub Releases に添付する。

- TARGET_REPO（既定: GITHUB_REPOSITORY）の RELEASE_TAG を作成または更新する
- 一時名 → 旧アセット退避 → 正式名 の順で置換する（失敗時に正式名のアセットを欠落させない）
- タグは常にビルド対象のコミットを指すように force 更新する

必要な環境変数: GH_TOKEN, GITHUB_REPOSITORY
任意: TARGET_REPO, CONFIG_SHA, GITHUB_SHA, RELEASE_TAG, GITHUB_RUN_ID
"""

from __future__ import annotations

import glob
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

TOKEN = os.environ["GH_TOKEN"]
REPO = os.environ.get("TARGET_REPO") or os.environ["GITHUB_REPOSITORY"]
SHA = os.environ.get("CONFIG_SHA") or os.environ["GITHUB_SHA"]
TARGET_COMMITISH = os.environ.get("TARGET_COMMITISH") or SHA
TAG = os.environ.get("RELEASE_TAG", "firmware-latest")
RUN_ID = os.environ.get("GITHUB_RUN_ID", "")
ATTEMPT = os.environ.get("GITHUB_RUN_ATTEMPT", "0")
SERVER = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
ART_DIR = sys.argv[1] if len(sys.argv) > 1 else "artifacts"

API = f"https://api.github.com/repos/{REPO}"
UPLOADS = f"https://uploads.github.com/repos/{REPO}"
HEADERS = {
    "Authorization": f"Bearer {TOKEN}",
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "zmk-ub-release",
}


def request(method: str, url: str, payload: dict | None = None):
    headers = dict(HEADERS)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode(errors="replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, raw


def upload(url: str, path: str) -> tuple[int, object]:
    headers = dict(HEADERS)
    headers["Content-Type"] = "application/octet-stream"
    with open(path, "rb") as fh:
        data = fh.read()
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode(errors="replace")


def main() -> int:
    files = sorted(glob.glob(os.path.join(ART_DIR, "*.uf2")))
    if not files:
        print(f"エラー: {ART_DIR} に uf2 がありません", file=sys.stderr)
        return 1

    run_url = f"{SERVER}/{REPO}/actions/runs/{RUN_ID}" if RUN_ID else ""
    body = f"commit: `{SHA}`"
    if run_url:
        body += f"\n\nbuild: {run_url}"

    status, release = request("GET", f"{API}/releases/tags/{TAG}")
    if status == 200:
        release_id = release["id"]
        print(f"release 更新: {TAG} (id={release_id})")
        bstatus, _ = request("PATCH", f"{API}/releases/{release_id}", {"body": body})
        if bstatus != 200:
            print(f"警告: release 本文の更新に失敗 ({bstatus})", file=sys.stderr)
    elif status == 404:
        print(f"release 作成: {TAG}")
        status, release = request(
            "POST",
            f"{API}/releases",
            {
                "tag_name": TAG,
                "target_commitish": TARGET_COMMITISH,
                "name": f"Firmware ({TAG})",
                "body": body,
            },
        )
        if status not in (200, 201):
            print(f"エラー: release 作成に失敗 {status}: {release}", file=sys.stderr)
            return 1
        release_id = release["id"]
    else:
        hint = " (トークンが無効・期限切れ・権限不足の可能性)" if status in (401, 403) else ""
        print(f"エラー: release 取得に失敗 {status}{hint}: {release}", file=sys.stderr)
        return 1

    # タグを今回のコミットへ移動（公開側に同一 SHA がミラーされる main 向け）
    if TARGET_COMMITISH == SHA:
        status, _ = request(
            "PATCH", f"{API}/git/refs/tags/{TAG}", {"sha": SHA, "force": True}
        )
        if status not in (200, 201):
            print(f"警告: タグ {TAG} の更新に失敗 ({status})", file=sys.stderr)

    status, assets = request("GET", f"{API}/releases/{release_id}/assets?per_page=100")
    existing = {}
    if status == 200:
        existing = {a["name"]: a["id"] for a in assets}

    for path in files:
        name = os.path.basename(path)
        # 失敗時に正式名のアセットを欠落させない順序で置換する:
        #   tmp アップロード → 旧アセットを退避名へ rename → tmp を正式名へ rename → 退避分を削除
        run_tag = RUN_ID or str(os.getpid())
        temp_name = f"{name}.{run_tag}.{ATTEMPT}.tmp"
        backup_name = f"{name}.{run_tag}.{ATTEMPT}.old"
        url = f"{UPLOADS}/releases/{release_id}/assets?name={urllib.parse.quote(temp_name)}"
        status, result = upload(url, path)
        if status not in (200, 201):
            print(f"エラー: {name} のアップロード失敗 {status}: {result}", file=sys.stderr)
            return 1
        new_id = result["id"]

        backup_id = None
        old_id = existing.get(name)
        if old_id:
            bstatus, _ = request(
                "PATCH", f"{API}/releases/assets/{old_id}", {"name": backup_name}
            )
            if bstatus == 200:
                backup_id = old_id
            else:
                print(f"警告: 旧 {name} の退避 rename に失敗 ({bstatus})", file=sys.stderr)

        rstatus, _ = request(
            "PATCH", f"{API}/releases/assets/{new_id}", {"name": name}
        )
        if rstatus != 200:
            print(f"エラー: {name} のリネームに失敗 ({rstatus})", file=sys.stderr)
            # tmp を残さず削除し、退避した旧アセットがあれば正式名へ戻す
            request("DELETE", f"{API}/releases/assets/{new_id}")
            if backup_id:
                request("PATCH", f"{API}/releases/assets/{backup_id}", {"name": name})
            return 1

        if backup_id:
            dstatus, _ = request("DELETE", f"{API}/releases/assets/{backup_id}")
            if dstatus not in (200, 204):
                print(
                    f"警告: 旧 {name} ({backup_name}) の削除に失敗 ({dstatus})",
                    file=sys.stderr,
                )

        print(f"添付: {name} ({os.path.getsize(path)} bytes)")

    print(f"完了: {SERVER}/{REPO}/releases/tag/{TAG}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
