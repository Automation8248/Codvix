import base64
import hashlib
import json
import os
import re
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import gdown
import requests

TARGET_OWNER = os.environ.get("TARGET_OWNER", "kaxv").strip()
TARGET_REPO = os.environ.get("TARGET_REPO", "Sparkflow").strip()
TARGET_BRANCH = os.environ.get("TARGET_BRANCH", "").strip()
STRIP_ROOT_FOLDER = os.environ.get("STRIP_ROOT_FOLDER", "true").strip().lower() not in {
    "0",
    "false",
    "no",
}

BASE_DIR = Path(__file__).resolve().parent
HISTORY_FILE = BASE_DIR / "history.json"

IGNORED_PARTS = {"__MACOSX"}
IGNORED_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini"}
PROTECTED_PATHS_LOWER = {"code logic/history.json"}
MAX_FILE_SIZE_BYTES = 95 * 1024 * 1024  # GitHub Contents API ~100 MB limit ke andar safe margin


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_history() -> dict:
    if not HISTORY_FILE.exists():
        return {"processed_drive_ids": [], "files": {}, "runs": []}

    raw = HISTORY_FILE.read_text(encoding="utf-8").strip()
    if not raw:
        return {"processed_drive_ids": [], "files": {}, "runs": []}

    data = json.loads(raw)
    data.setdefault("processed_drive_ids", [])
    data.setdefault("files", {})
    data.setdefault("runs", [])
    return data


def save_history(history: dict) -> None:
    HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
    HISTORY_FILE.write_text(
        json.dumps(history, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def extract_drive_file_id(drive_input: str) -> str:
    value = drive_input.strip()
    patterns = [
        r"/file/d/([a-zA-Z0-9_-]{10,})",
        r"/d/([a-zA-Z0-9_-]{10,})",
        r"[?&]id=([a-zA-Z0-9_-]{10,})",
    ]
    for pattern in patterns:
        match = re.search(pattern, value)
        if match:
            return match.group(1)

    if re.fullmatch(r"[a-zA-Z0-9_-]{10,}", value):
        return value

    raise ValueError(f"Valid Google Drive file link ya ID nahi mila: {value}")


def sanitize_zip_member(name: str) -> str | None:
    normalized = name.replace("\\", "/").strip()
    if not normalized or normalized.endswith("/"):
        return None

    while normalized.startswith("./"):
        normalized = normalized[2:]

    if not normalized or normalized.startswith("/"):
        return None

    parts = [p for p in normalized.split("/") if p]
    if not parts:
        return None

    if any(p == ".." for p in parts):
        return None

    if any(p in IGNORED_PARTS for p in parts):
        return None

    if parts[-1] in IGNORED_NAMES:
        return None

    if len(parts[0]) == 2 and parts[0][1] == ":" and parts[0][0].isalpha():
        return None

    return "/".join(parts)


def strip_common_root_folder(
    entries: list[tuple[str, zipfile.ZipInfo]],
) -> list[tuple[str, zipfile.ZipInfo]]:
    split_paths = [rel_path.split("/") for rel_path, _ in entries]
    if not split_paths or any(len(parts) < 2 for parts in split_paths):
        return entries

    top_folders = {parts[0] for parts in split_paths}
    if len(top_folders) == 1:
        stripped_folder = next(iter(top_folders))
        print(f"Common outer folder '{stripped_folder}/' hata diya gaya hai.")
        return [
            ("/".join(parts[1:]), info)
            for parts, (_, info) in zip(split_paths, entries)
        ]
    return entries


def compute_sha256(raw_bytes: bytes) -> str:
    return hashlib.sha256(raw_bytes).hexdigest()


def compute_git_blob_sha(raw_bytes: bytes) -> str:
    header = f"blob {len(raw_bytes)}\0".encode("ascii")
    return hashlib.sha1(header + raw_bytes).hexdigest()


def get_target_branch(session: requests.Session) -> str:
    if TARGET_BRANCH:
        return TARGET_BRANCH

    url = f"https://api.github.com/repos/{TARGET_OWNER}/{TARGET_REPO}"
    resp = session.get(url, timeout=30)
    if resp.status_code != 200:
        raise RuntimeError(
            f"Repo '{TARGET_OWNER}/{TARGET_REPO}' access nahi ho paaya ({resp.status_code}): {resp.text}. "
            "Check karein ki KAXV_TOKEN valid hai aur usme write permission hai."
        )
    return resp.json().get("default_branch", "main")


def get_remote_file_info(session: requests.Session, rel_path: str, branch: str) -> dict | None:
    encoded_path = quote(rel_path, safe="/")
    url = f"https://api.github.com/repos/{TARGET_OWNER}/{TARGET_REPO}/contents/{encoded_path}"
    resp = session.get(url, params={"ref": branch}, timeout=30)

    if resp.status_code == 200:
        data = resp.json()
        if isinstance(data, dict) and data.get("type") == "file":
            return data
        raise RuntimeError(
            f"Path '{rel_path}' repo mein pehle se ek folder/symlink ke roop mein maujood hai."
        )

    if resp.status_code == 404:
        return None

    raise RuntimeError(
        f"Remote check fail hua '{rel_path}' ke liye ({resp.status_code}): {resp.text}"
    )


def push_file_to_github(
    session: requests.Session,
    rel_path: str,
    raw_bytes: bytes,
    branch: str,
    existing_sha: str | None,
    commit_message: str,
) -> None:
    encoded_path = quote(rel_path, safe="/")
    url = f"https://api.github.com/repos/{TARGET_OWNER}/{TARGET_REPO}/contents/{encoded_path}"

    payload = {
        "message": commit_message,
        "content": base64.b64encode(raw_bytes).decode("ascii"),
        "branch": branch,
    }
    if existing_sha:
        payload["sha"] = existing_sha

    resp = session.put(url, json=payload, timeout=60)
    if resp.status_code not in (200, 201):
        raise RuntimeError(
            f"Push fail hua '{rel_path}' ke liye ({resp.status_code}): {resp.text}"
        )


def write_step_summary(lines: list[str]) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main() -> None:
    drive_link = os.environ.get("DRIVE_LINK", "").strip()
    kaxv_token = os.environ.get("KAXV_TOKEN", "").strip()

    if not drive_link:
        raise RuntimeError("DRIVE_LINK input khali hai.")
    if not kaxv_token:
        raise RuntimeError("KAXV_TOKEN secret set nahi hai.")

    drive_id = extract_drive_file_id(drive_link)
    history = load_history()

    if drive_id in history["processed_drive_ids"]:
        msg = f"Drive file ID '{drive_id}' pehle hi process ho chuki hai. Repeat avoid karne ke liye skip kiya."
        print(msg)
        write_step_summary(
            [
                "### Sparkflow Sync Summary",
                "",
                f"- **Status:** Skipped (duplicate Drive link: `{drive_id}`)",
            ]
        )
        return

    session = requests.Session()
    session.headers.update(
        {
            "Authorization": f"Bearer {kaxv_token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
    )

    branch = get_target_branch(session)
    print(f"Target Repo: {TARGET_OWNER}/{TARGET_REPO} (branch: {branch})")
    print(f"Drive File ID: {drive_id}")

    created: list[str] = []
    updated: list[str] = []
    skipped: list[str] = []
    failed: list[str] = []
    timestamp = now_iso()

    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            zip_path = Path(tmpdir) / "payload.zip"
            print("Google Drive se ZIP download ho rahi hai...")
            downloaded = gdown.download(id=drive_id, output=str(zip_path), quiet=False)

            if not downloaded or not zip_path.exists():
                raise RuntimeError(
                    "ZIP download fail hua. Confirm karein ki Drive file 'Anyone with the link - Viewer' par set hai."
                )

            if not zipfile.is_zipfile(zip_path):
                raise RuntimeError(
                    "Downloaded file valid ZIP nahi hai. Check karein ki link ek .zip file ka hai aur publicly accessible hai."
                )

            raw_entries: list[tuple[str, zipfile.ZipInfo]] = []
            with zipfile.ZipFile(zip_path, "r") as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    rel_path = sanitize_zip_member(info.filename)
                    if not rel_path:
                        continue
                    raw_entries.append((rel_path, info))

                if STRIP_ROOT_FOLDER:
                    raw_entries = strip_common_root_folder(raw_entries)

                valid_entries: list[tuple[str, zipfile.ZipInfo]] = []
                for rel_path, info in raw_entries:
                    if rel_path.lower() in PROTECTED_PATHS_LOWER:
                        print(f"[SKIP - PROTECTED] {rel_path}")
                        skipped.append(rel_path)
                        continue
                    valid_entries.append((rel_path, info))

                if not valid_entries:
                    raise RuntimeError("ZIP file ke andar koi valid code file nahi mili.")

                print(f"Total valid files mili: {len(valid_entries)}")

                for rel_path, info in valid_entries:
                    try:
                        with zf.open(info, "r") as f:
                            raw_bytes = f.read()

                        if len(raw_bytes) > MAX_FILE_SIZE_BYTES:
                            raise RuntimeError(
                                f"File size {len(raw_bytes)} bytes hai, jo GitHub Contents API limit se bada hai."
                            )

                        sha256_hex = compute_sha256(raw_bytes)
                        blob_sha = compute_git_blob_sha(raw_bytes)

                        remote_info = get_remote_file_info(session, rel_path, branch)
                        prev_entry = history["files"].get(rel_path)

                        if remote_info is not None:
                            existing_sha = remote_info["sha"]
                            if existing_sha == blob_sha:
                                print(f"[SKIP - SAME CONTENT] {rel_path}")
                                skipped.append(rel_path)
                                if not prev_entry:
                                    history["files"][rel_path] = {
                                        "sha256": sha256_hex,
                                        "last_drive_id": drive_id,
                                        "last_drive_link": drive_link,
                                        "action": "unchanged",
                                        "updates_count": 0,
                                        "updated_at": timestamp,
                                    }
                                continue

                            action_label = (
                                "tracked file update" if prev_entry else "existing file update"
                            )
                            print(f"[UPDATE - {action_label}] {rel_path}")
                            push_file_to_github(
                                session=session,
                                rel_path=rel_path,
                                raw_bytes=raw_bytes,
                                branch=branch,
                                existing_sha=existing_sha,
                                commit_message=f"chore: update {rel_path} from Drive zip ({drive_id})",
                            )
                            updates_count = (
                                int(prev_entry.get("updates_count", 0)) + 1 if prev_entry else 1
                            )
                            history["files"][rel_path] = {
                                "sha256": sha256_hex,
                                "last_drive_id": drive_id,
                                "last_drive_link": drive_link,
                                "action": "updated",
                                "updates_count": updates_count,
                                "updated_at": timestamp,
                            }
                            updated.append(rel_path)
                        else:
                            print(f"[CREATE] {rel_path}")
                            push_file_to_github(
                                session=session,
                                rel_path=rel_path,
                                raw_bytes=raw_bytes,
                                branch=branch,
                                existing_sha=None,
                                commit_message=f"feat: add {rel_path} from Drive zip ({drive_id})",
                            )
                            history["files"][rel_path] = {
                                "sha256": sha256_hex,
                                "last_drive_id": drive_id,
                                "last_drive_link": drive_link,
                                "action": "created",
                                "updates_count": 0,
                                "updated_at": timestamp,
                            }
                            created.append(rel_path)

                    except Exception as exc:
                        print(f"[ERROR] {rel_path}: {exc}", file=sys.stderr)
                        failed.append(f"{rel_path}: {exc}")

        if not failed:
            history["processed_drive_ids"].append(drive_id)

        history["runs"].append(
            {
                "timestamp": timestamp,
                "drive_id": drive_id,
                "drive_link": drive_link,
                "created": created,
                "updated": updated,
                "skipped": skipped,
                "failed": failed,
            }
        )

    finally:
        save_history(history)

    summary_lines = [
        "### Sparkflow Sync Summary",
        "",
        f"- **Target:** `{TARGET_OWNER}/{TARGET_REPO}` (`{branch}`)",
        f"- **Drive ID:** `{drive_id}`",
        f"- **Created:** {len(created)}",
        f"- **Updated:** {len(updated)}",
        f"- **Skipped:** {len(skipped)}",
        f"- **Failed:** {len(failed)}",
    ]
    write_step_summary(summary_lines)

    print(
        f"\nDone! Created: {len(created)}, Updated: {len(updated)}, "
        f"Skipped: {len(skipped)}, Failed: {len(failed)}"
    )

    if failed:
        print(
            "Kuch files fail hui hain isliye drive_id processed list mein add nahi kiya gaya.",
            file=sys.stderr,
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
