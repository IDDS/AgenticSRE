"""Endpoint validation and size-limited JSON transport shared by checks and diagnosis."""
import ipaddress
import json
import re
from urllib.parse import urlsplit

import requests


def endpoint(value):
    """Only accept a base address. Credentials belong at the deployment gateway."""
    if not isinstance(value, str):
        raise ValueError
    value = value.strip()
    if not value:
        return ""
    parsed = urlsplit(value)
    host = parsed.hostname
    if (parsed.scheme not in ("http", "https") or not host or parsed.username is not None
            or parsed.port == 0 or len(value) > 1024 or re.search(r"[^a-zA-Z0-9._:/\[\]~-]", value)
            or ".." in parsed.path.split("/") or host.endswith(".internal.google")):
        raise ValueError
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if not re.fullmatch(r"[a-zA-Z0-9._-]+", host) or re.fullmatch(r"[.0-9]+", host):
            raise ValueError
    else:
        address = getattr(address, "ipv4_mapped", None) or address
        if address.is_link_local or address.is_multicast or address.is_unspecified:
            raise ValueError
    return value.rstrip("/")


def request_json(url, path, *, params=None, body=None):
    # No redirects, ambient .netrc credentials or forwarding client headers.
    with requests.Session() as session:
        session.trust_env = False
        with session.request("POST" if body else "GET", url + path, params=params, json=body,
                             allow_redirects=False, timeout=(3, 5), stream=True) as response:
            if response.status_code != 200:
                raise requests.HTTPError(response=response)
            result = bytearray()
            for chunk in response.iter_content(65536):
                result.extend(chunk)
                if len(result) > 2_000_000:
                    raise ValueError
            data = json.loads(result)
            if not isinstance(data, dict) or data.get("errors") or data.get("error"):
                raise ValueError
            return data
