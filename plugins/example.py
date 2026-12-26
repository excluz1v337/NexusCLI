"""A minimal NexusCLI plugin: summarize a string without dependencies."""


def run(payload: dict) -> dict:
    text = payload.get("text", "")
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    return {"characters": len(text), "words": len(text.split()), "lines": len(text.splitlines())}
