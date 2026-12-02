"""huntarr — automated music acquisition and library orchestrator.

One container, four responsibilities, replacing Lidarr + soularr ×3:

    SYNC       Spotify saved albums + playlists  →  wants DB
    RECONCILE  wants                             ⇄  beets DB (owned-oracle)
    HUNT       slskd / Prowlarr search → ranked candidates → enqueue best
    MIRROR     Spotify playlists → Navidrome playlists (Subsonic)

Layered architecture:
    Layer 0  domain.py, config.py, storage.py, lock.py
    Layer 1  db.py, http_client.py, dockerctl.py, notify.py
    Layer 2  state.py, auth.py, library.py, blocklist.py, libquery.py, sp_store.py
    Layer 3  slskd_client.py, prowlarr.py, spotify.py, spgql.py, spsync.py,
             playlist_sync.py, mb.py, listenbrainz.py, subsonic.py, ytmusic.py
    Layer 4  pipeline.py, beetcmd.py, beetsops.py, jobs.py, libops.py,
             downloads.py, recovery.py, helpers/library_remove.py
    Layer 5  cli.py, scheduler.py, web/ (context, router, common, server, routes)
"""

__version__ = "5.0.0"
