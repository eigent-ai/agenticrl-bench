"""Read-only client for reasoning about a proposed publication without GPUs.

See OPERATIONS.md.  This client translates requests only.  The deployment
supplies the decision and validates native DTE frames.
"""

from importlib import import_module


def _request(operation, **fields):
    package = import_module("areal.engine.awex.dte")
    inspect = getattr(package, "inspect_publication", None)
    if inspect is not None:
        return inspect({"operation": operation, **fields})

    # Compatibility for deployments using the two original entry points.
    module = package.__name__ + ".colocate"
    try:
        api = import_module(module)
    except ModuleNotFoundError as exc:
        if exc.name != module:
            raise
        raise AssertionError(
            "No publication diagnostics; see lab/OPERATIONS.md"
        ) from None
    if operation == "plan":
        return api.select_mode(fields.pop("version"), **fields)
    return api.validate_delta(fields.pop("payload"), fields.pop("specs"), **fields)


def plan(version, **state):
    """Inspect an idle session, without scheduling a transfer."""
    return _request("plan", version=version, **state)


def decode(payload, specs, **versions):
    """Inspect a native frame against its source contract without applying it."""
    return _request("decode", payload=payload, specs=specs, **versions)
