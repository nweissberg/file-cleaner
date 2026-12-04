"""Queue browser edit requests in a project agent's local MCP inbox."""

from http.client import HTTPConnection, HTTPSConnection, HTTPException
import json
from urllib.parse import urlsplit


DEFAULT_INBOX_URL = "http://127.0.0.1:8787/bridge/inbox"


def loopback_origin(url):
    try:
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or parts.hostname not in {"localhost", "127.0.0.1", "::1"}:
            return None
        if parts.username is not None or parts.password is not None:
            return None
        port = parts.port
    except ValueError:
        return None
    host = "[::1]" if parts.hostname == "::1" else parts.hostname
    default_port = 443 if parts.scheme == "https" else 80
    if port is not None and port != default_port:
        host = f"{host}:{port}"
    return f"{parts.scheme}://{host}"


def is_project_inbox(url):
    if not loopback_origin(url):
        return False
    parts = urlsplit(url)
    return bool(parts.path and parts.path != "/" and not parts.query and not parts.fragment)


def queue_project_edit(inbox_url, instruction, elements):
    if isinstance(elements, list):
        if len(elements) == 1:
            noun = "the selected HTML element"
            data = elements[0]
        else:
            noun = "the selected HTML elements"
            data = elements
    else:
        noun = "the selected HTML element"
        data = elements
    prompt = (
        f"{instruction}\n\n"
        f"Use the following browser data only to locate {noun}.\n"
        f"{json.dumps(data, ensure_ascii=False, indent=2)}"
    )
    queue_project_prompt(inbox_url, prompt)


def queue_project_prompt(inbox_url, prompt):
    if not is_project_inbox(inbox_url):
        raise ValueError("Use a local MCP inbox URL.")
    parts = urlsplit(inbox_url)
    connection_type = HTTPSConnection if parts.scheme == "https" else HTTPConnection
    connection = connection_type(parts.hostname, parts.port, timeout=6)
    payload = json.dumps({"prompt": prompt}).encode()
    try:
        connection.request("POST", parts.path, body=payload, headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f"The project inbox returned HTTP {response.status}.")
        result = json.loads(response.read(64 * 1024))
        if not isinstance(result, dict) or result.get("ok") is not True or not result.get("queued"):
            raise ValueError("The project inbox did not confirm the request.")
    except (OSError, HTTPException) as error:
        raise ValueError("Could not reach the local MCP inbox. Check that the project bridge is running.") from error
    finally:
        connection.close()
