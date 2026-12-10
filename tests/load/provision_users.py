#!/usr/bin/env python3
"""Provision distinct demo users for tests/load/k6.js in an isolated deployment."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def post(url: str, payload: dict[str, str]) -> tuple[int, dict[str, object]]:
    request = Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read())
    except HTTPError as error:
        return error.code, json.loads(error.read() or b"{}")


def main() -> None:
    base = os.environ["BASE_URL"].rstrip("/")
    count = int(os.environ.get("COUNT", "1000"))
    domain = os.environ.get("EMAIL_DOMAIN", "load.example.com")
    password = os.environ["LOAD_TEST_PASSWORD"]
    if count < 1 or count > 10000:
        raise ValueError("COUNT must be between 1 and 10000")
    users: list[dict[str, str]] = []
    for index in range(count):
        email = f"tengine-load-{index:05d}@{domain}"
        status, _body = post(
            f"{base}/auth/register",
            {"email": email, "password": password, "mode": "MARGIN"},
        )
        if status not in (201, 409):
            raise RuntimeError(f"registration failed for {email}: HTTP {status}")
        users.append({"email": email, "password": password})
        if (index + 1) % 100 == 0:
            print(f"prepared {index + 1}/{count} accounts")
        time.sleep(0.01)

    destination = Path(__file__).with_name("users.json")
    destination.write_text(json.dumps(users, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {len(users)} test credentials to {destination}")


if __name__ == "__main__":
    main()
