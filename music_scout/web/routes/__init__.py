"""Importing this package registers every route with the router."""
from music_scout.web.routes import (  # noqa: F401
    artists,
    auth,
    automation,
    beets,
    core,
    discover,
    downloads,
    jobs,
    library,
    recovery,
    spotify,
    wants,
    ytmusic,
)
