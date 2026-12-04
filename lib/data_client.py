"""Panel client for the local recovery service."""

from __future__ import annotations

from array import array
from contextlib import contextmanager
import json
import os
import socket

from lib.data_actions import DATA_MESSAGE_BYTES, DATA_SOCKET, read_data_message
from lib.data_preview import COMPARE_REPLY_BYTES


class RecoveryRequestUnconfirmed(ValueError):
    """The local recovery service returned a public reason for uncertainty."""


def exchange(message: dict) -> dict:
    data = (json.dumps(message) + "\n").encode()
    if len(data) > DATA_MESSAGE_BYTES:
        raise ValueError("Recovery message exceeds the size limit")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(8)
        connection.connect(DATA_SOCKET)
        connection.sendall(data)
        with connection.makefile("rb") as stream:
            response = read_data_message(stream)
    if not isinstance(response, dict):
        raise ValueError("Invalid recovery response")
    if response.get("ok") is False and isinstance(response.get("error"), str):
        raise RecoveryRequestUnconfirmed(response["error"])
    if response.get("ok") is not True or not isinstance(response.get("result"), dict):
        raise ValueError("Invalid recovery response")
    return response["result"]


@contextmanager
def compare_versions(parameters: dict):
    request = (json.dumps({"action": "data-compare", "parameters": parameters}) + "\n").encode()
    if len(request) > DATA_MESSAGE_BYTES:
        raise ValueError("Comparison request exceeds the size limit")
    descriptors = []
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(8)
            connection.connect(DATA_SOCKET)
            connection.sendall(request)
            received = array("i")
            marker, ancillary, flags, _ = connection.recvmsg(1, socket.CMSG_SPACE(2 * received.itemsize), socket.MSG_CMSG_CLOEXEC)
            for level, kind, payload in ancillary:
                if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                    received.frombytes(payload[:len(payload) - len(payload) % received.itemsize])
            descriptors = received.tolist()
            if marker != b"P" or flags & socket.MSG_CTRUNC:
                raise RecoveryRequestUnconfirmed("File comparison requires the updated local recovery service.")
            with connection.makefile("rb") as stream:
                raw = stream.readline(COMPARE_REPLY_BYTES + 1)
            if len(raw) > COMPARE_REPLY_BYTES or not raw.endswith(b"\n"):
                raise ValueError("Invalid comparison response")
            response = json.loads(raw)
        if not isinstance(response, dict):
            raise ValueError("Invalid comparison response")
        if response.get("busy") is True:
            raise RecoveryRequestUnconfirmed("File previews are busy. Try Compare versions again in a moment.")
        if response.get("ok") is not True:
            raise ValueError("The finding or storage changed, or the report could not be read. Reload the findings and check the task’s mounts before trying again.")
        result = response["result"]
        if len(result["versions"]) != 2 or sum("mime" in item for item in result["versions"]) != len(descriptors):
            raise ValueError("Incomplete comparison response")
        yield result, descriptors
    finally:
        for descriptor in descriptors:
            os.close(descriptor)
