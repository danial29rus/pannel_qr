#!/usr/bin/env python3
"""Create the frontend's separate Basic Auth password file. Requires OpenSSL 3."""
import argparse
import getpass
import os
from pathlib import Path
import re
import subprocess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--username", default="panel")
    parser.add_argument("--file", type=Path, default=Path(__file__).resolve().parents[1] / ".secrets/panel.htpasswd")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args.username):
        parser.error("Username must contain only ASCII letters, numbers, underscores or hyphens")
    password = getpass.getpass("Separate Basic Auth password (at least 16 characters): ")
    if len(password) < 16 or "\n" in password or "\r" in password:
        raise SystemExit("Use at least 16 characters without line breaks")
    if password != getpass.getpass("Repeat Basic Auth password: "):
        raise SystemExit("Passwords do not match")
    # Password is sent over stdin, never through argv, environment or shell.
    result = subprocess.run(["openssl", "passwd", "-6", "-stdin"], input=password + "\n", text=True, capture_output=True, check=True)
    encoded = result.stdout.strip()
    if not encoded.startswith("$6$"):
        raise SystemExit("OpenSSL did not return a SHA-512 crypt password hash")
    args.file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(args.file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(f"{args.username}:{encoded}\n")
    # Nginx's unprivileged worker needs read access inside the read-only mount.
    args.file.chmod(0o644)
    print(f"Basic Auth configured for user {args.username}; password hash saved to {args.file}")


if __name__ == "__main__":
    main()
