"""OpenThread operational dataset TLV decoding (read-only).

Decodes the hex TLV form returned by OTBR (``GET /api/datasets/active``,
``ot-ctl dataset active -x``) and embedded in the GL-S200 ``get_status``
response. Decoding only: this module never builds or writes a dataset.
"""
from __future__ import annotations

from typing import Any


# MeshCoP dataset TLV types (OpenThread MeshCoP::Tlv::Type).
TLV_CHANNEL = 0
TLV_PAN_ID = 1
TLV_EXT_PAN_ID = 2
TLV_TIMESTAMP = 3
TLV_NETWORK_KEY = 4
TLV_NETWORK_NAME = 5
TLV_PSKC = 6
TLV_SECURITY_POLICY = 7
TLV_MESH_LOCAL_PREFIX = 8


def _format_ipv6_prefix(raw: bytes) -> str | None:
    if len(raw) < 8:
        return None
    groups = [int.from_bytes(raw[index : index + 2], "big") for index in range(0, 8, 2)]
    groups.extend([0, 0, 0, 0])
    return ":".join(f"{group:x}" for group in groups)


def decode_dataset_tlvs(hex_text: Any) -> dict[str, Any] | None:
    """Decode a hex dataset TLV string into named fields.

    Returns None when the input is not plausible TLV hex. Credential fields
    (network_key, pskc) are included: callers must keep the result out of
    snapshots, history, exports, and logs. Use :func:`dataset_public_view`
    for anything that leaves the admin channel.
    """
    if not isinstance(hex_text, str):
        return None
    text = hex_text.strip().lower()
    if text.startswith("0x"):
        text = text[2:]
    if not text or len(text) % 2 or any(char not in "0123456789abcdef" for char in text):
        return None
    try:
        data = bytes.fromhex(text)
    except ValueError:
        return None
    fields: dict[str, Any] = {}
    offset = 0
    while offset + 2 <= len(data):
        tlv_type = data[offset]
        length = data[offset + 1]
        value = data[offset + 2 : offset + 2 + length]
        if len(value) < length:
            return None
        offset += 2 + length
        if tlv_type == TLV_CHANNEL and length >= 3:
            fields["channel"] = int.from_bytes(value[1:3], "big")
        elif tlv_type == TLV_PAN_ID and length == 2:
            fields["pan_id"] = f"0x{value.hex()}"
        elif tlv_type == TLV_EXT_PAN_ID and length == 8:
            fields["ext_pan_id"] = value.hex()
        elif tlv_type == TLV_TIMESTAMP and length == 8:
            fields["active_timestamp"] = value.hex()
        elif tlv_type == TLV_NETWORK_KEY and length == 16:
            fields["network_key"] = value.hex()
        elif tlv_type == TLV_NETWORK_NAME:
            fields["network_name"] = value.split(b"\x00")[0].decode("utf-8", "replace")
        elif tlv_type == TLV_PSKC and length == 16:
            fields["pskc"] = value.hex()
        elif tlv_type == TLV_SECURITY_POLICY and length >= 3:
            fields["security_policy"] = {
                "rotation_hours": int.from_bytes(value[0:2], "big"),
                "flags": value[2],
            }
        elif tlv_type == TLV_MESH_LOCAL_PREFIX and length >= 8:
            prefix = _format_ipv6_prefix(value[:8])
            prefix_length = value[8] if length >= 9 else 64
            if prefix:
                fields["mesh_local_prefix"] = f"{prefix}/{prefix_length}"
    return fields or None


_PUBLIC_FIELDS = ("network_name", "channel", "pan_id", "ext_pan_id", "mesh_local_prefix", "active_timestamp")


def dataset_public_view(dataset: dict[str, Any] | None) -> dict[str, Any]:
    """The non-credential subset of a decoded dataset, safe for snapshots."""
    if not dataset:
        return {}
    return {key: dataset[key] for key in _PUBLIC_FIELDS if key in dataset}
