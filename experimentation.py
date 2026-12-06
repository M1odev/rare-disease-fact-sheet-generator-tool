"""Send a sample fact-sheet request to the local service."""

import json
import os

import requests


def main() -> None:
    server_url = os.environ.get(
        "FACTSHEET_SERVER_URL", "http://127.0.0.1:8010"
    ).rstrip("/")
    headers = {"Accept": "application/json"}
    tool_token = os.environ.get("FACTSHEET_TOOL_TOKEN")
    if tool_token:
        headers["Authorization"] = f"Bearer {tool_token}"

    response = requests.post(
        f"{server_url}/tool/fact-sheet",
        json={"disease": "FOP"},
        headers=headers,
        timeout=(5, 120),
    )
    try:
        result = response.json()
    except requests.exceptions.JSONDecodeError:
        result = {"response": response.text}

    print(f"HTTP {response.status_code}")
    print(json.dumps(result, indent=2))
    response.raise_for_status()


if __name__ == "__main__":
    main()
