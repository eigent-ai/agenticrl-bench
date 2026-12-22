"""Ship the pinned DTE codec and separated deployment, not the colocated service.

This is a build-time source projection. The upstream tree is authenticated
*before* projection, and the projected tree and both lab manifests are pinned
separately. No wheels, network access or runtime import hooks are involved.
"""

import ast


def span(text, start, end=None):
    if text.count(start) != 1 or (end is not None and text.count(end) != 1):
        raise ValueError(f"upstream DTE boundary changed: {start!r} / {end!r}")
    lo = text.index(start)
    return text[lo : text.index(end, lo) if end is not None else len(text)]


def without(text, start, end=None):
    return text.replace(span(text, start, end), "")


def separated(source):
    # Keep the two deployed separation wire variants, including mixed-dtype
    # grouping. The disjoint job has independent writers and readers in one
    # combined world. It has no IPC partner, local apply or bidirectional role.
    body = span(source, "from __future__", "def _self_apply_payloads")
    body = without(body, "from dte.core.codec", "from dte.core.delta_p2p")
    body = without(body, "    build_send_payloads_by_op,", "    op_key,")
    body = body.replace(
        span(body, "__all__ =", "def two_round_delta_exchange"),
        '__all__ = ["two_round_delta_exchange"]\n\n\n',
    )
    check = """    if send_plan.operations and recv_plan.operations:
        raise ValueError("separated workers have a single direction")
    if any(rank != peer for rank, peer in train_to_infer_device_mapping.items()):
        raise ValueError("separated workers use native process group ranks")
    if transfer_rank in send_plan.operations or transfer_rank in recv_plan.operations:
        raise ValueError("a separated transfer cannot target its own rank")
"""
    point = "    send_ops = dict(send_plan.operations)"
    if body.count(point) != 2:
        raise ValueError("unexpected separated transfer variants")
    return (
        header("Separated DTE transport for disjoint process groups.")
        + body.replace(point, check + point).rstrip()
        + "\n"
    )


def header(description):
    return (
        '# Licensed under the Apache License, Version 2.0\n"""'
        + description
        + '"""\n\n'
    )


def project(modules):
    """Narrow the pinned runtime in place. Keep original licenses and dense AWEX."""
    old = modules.pop("dte/core/colocate_protocol.py").decode()
    modules["dte/core/separation.py"] = separated(old).encode()
    for role in ("megatron", "sglang"):
        name = f"areal/engine/awex/adapters/{role}_adapter.py"
        data = modules[name]
        path = b"from dte.core.colocate_protocol import ("
        if data.count(path) != 1:
            raise ValueError(f"unexpected separation caller in {name}")
        modules[name] = data.replace(path, b"from dte.core.separation import (")

    # The separated sender starts from dense parameters plus masks. Do not
    # include a decoded-frame -> peer-payload implementation in the starter.
    name = "dte/core/delta_p2p.py"
    p = modules[name].decode()
    body = header("Separated AWEX sender masks and receiver buffers.")
    body += span(p, "from __future__", "import logging")
    body += span(p, "from dataclasses", "logger =").replace("DecodedDelta, ", "")
    body += span(p, "@dataclass", "def _empty_payload(op)")
    body += span(p, "def nnz_vector", "def build_send_payloads_by_op_from_delta")
    body += span(p, "def allocate_recv_buffers")
    modules[name] = body.encode()

    name = "dte/backends/awex_backend.py"
    backend = modules[name].decode()
    body = header("AWEX plan adapter for the separated runtime.")
    body += span(backend, "from __future__", "def install_dte_delta_apply")
    body += span(backend, "class AwexTransport", "    def send(")
    body += """    def send(self, plan: Plan, payloads: list[Payload]) -> None:
        self._staged = payloads

    def recv(self, plan: Plan) -> list[Payload]:
        raise NotImplementedError(_NEEDS_CLUSTER)
"""
    modules[name] = body.encode()
    name = "dte/transport.py"
    modules[name] = without(
        modules[name].decode(), "    def colocate_apply(", "    def teardown("
    ).encode()

    name = "dte/engine.py"
    engine = without(
        modules[name].decode(),
        "    # ------------------------------------------------ receiver (IPC-fed)",
        "    @property\n    def base_version",
    )
    engine = engine.replace(
        span(engine, "            transport: the byte-mover.", "            mode: "),
        "            transport: the byte-mover for push/pull.\n",
    )
    modules[name] = engine.replace("    DecodedDelta,\n", "").encode()

    for name, data in modules.items():
        if name.startswith("dte/") and name.endswith(".py"):
            ast.parse(data, filename=name)
        if name.endswith(".py") and any(
            key in data
            for key in (
                b"colocate_protocol",
                b"apply_delta_colocate",
                b"install_dte_delta_apply",
                b"apply_decoded_delta_colocate",
                b"build_send_patches_from_delta",
                b"build_send_payloads_by_op_from_delta",
                b"colocate_apply(",
            )
        ):
            raise ValueError(f"unexpected high-level DTE dependency: {name}")
