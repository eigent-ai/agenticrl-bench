"""Register only in the candidate framework workers on the submission path."""
import os

if os.environ.get("EP_VARIANT") == "candidate":
    from integration import register

    register()
