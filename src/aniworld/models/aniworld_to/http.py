"""Errors for aniworld.to pages that are not the page that was asked for."""


class AniworldPageError(RuntimeError):
    """aniworld.to answered, but not with the page that was asked for."""
