"""huntarr — automated music acquisition and library orchestrator.

One container, four responsibilities, replacing Lidarr + soularr ×3:

    SYNC       Spotify saved albums + playlists  →  wants DB
    RECONCILE  wants                             ⇄  beets DB (owned-oracle)
    HUNT       slskd / Prowlarr / YTMusic search → ranked candidates → enqueue best
    MIRROR     Spotify playlists → Navidrome playlists (Subsonic)

Strict 6-layer DAG architecture (enforced by tests/test_architecture.py):
    Layer 0  domain.py, ports.py, config.py, envparse.py, ui_settings.py,
             spotify_creds.py, storage.py, lock.py, matching.py,
             proc_identity.py, pass_trigger.py, netaddr.py
    Layer 1  db.py, http_client.py, dockerctl.py, notify.py, proc_registry.py,
             ttl_cache.py, throttle.py, passwords.py
    Layer 2  repos/ (base, wants, sources, peers, artists, events, spotify, bundles), state.py,
             auth.py, audit.py, library.py, blocklist.py,
             libquery_common.py, libquery_albums.py, libquery_artists.py,
             libquery_tracks.py, libquery_facets.py, libquery_hygiene.py,
             libquery_ops.py, libquery_stats.py, libquery.py,
             helpers/library_remove.py
    Layer 3  slskd_client.py, prowlarr.py, spotify.py, spgql.py, mb.py,
             listenbrainz.py, subsonic.py, ytmusic_errors.py, ytmusic_cookies.py,
             ytdlp.py, ytmusic_account.py, ytmusic_search.py, ytmusic_download.py
    Layer 4  spsync.py, playlist_sync.py, seeding.py, reconcile.py, hunting.py,
             pipeline.py, beetcmd.py, beets_watcher.py, beets_quarantine.py,
             beets_scripts.py, beetsops.py, jobs.py, job_finalizers.py, libops.py,
             downloads.py, recovery.py, count_backfill.py
    Layer 5  __main__.py, cli.py, scheduler.py,
             web/ (context, router, cookies, common, server, framing,
             admission, identity, routes/*)
"""
from __future__ import annotations

__version__ = "5.0.0"

LAYER_MAP: dict[str, int] = {
    # Layer 0 — pure domain, ports, config, storage, locks, address normalisation
    "huntarr": 0,
    "huntarr.domain": 0,
    "huntarr.matching": 0,
    "huntarr.ports": 0,
    "huntarr.lock": 0,
    "huntarr.config": 0,
    "huntarr.envparse": 0,
    "huntarr.ui_settings": 0,
    "huntarr.spotify_creds": 0,
    "huntarr.storage": 0,
    "huntarr.proc_identity": 0,
    "huntarr.pass_trigger": 0,
    "huntarr.netaddr": 0,
    # Layer 1 — infrastructure (DB, HTTP, Docker, notify, process/cache primitives)
    "huntarr.db": 1,
    "huntarr.http_client": 1,
    "huntarr.dockerctl": 1,
    "huntarr.notify": 1,
    "huntarr.proc_registry": 1,
    "huntarr.ttl_cache": 1,
    "huntarr.throttle": 1,
    "huntarr.passwords": 1,
    # Layer 2 — state repositories, auth, beets library oracle & read-only queries
    "huntarr.blocklist": 2,
    "huntarr.repos": 2,
    "huntarr.repos.base": 2,
    "huntarr.repos.events": 2,
    "huntarr.repos.peers": 2,
    "huntarr.repos.artists": 2,
    "huntarr.repos.wants": 2,
    "huntarr.repos.sources": 2,
    "huntarr.repos.spotify": 2,
    "huntarr.repos.bundles": 2,
    "huntarr.state": 2,
    "huntarr.auth": 2,
    "huntarr.audit": 2,
    "huntarr.library": 2,
    "huntarr.libquery_common": 2,
    "huntarr.libquery_albums": 2,
    "huntarr.libquery_artists": 2,
    "huntarr.libquery_tracks": 2,
    "huntarr.libquery_facets": 2,
    "huntarr.libquery_hygiene": 2,
    "huntarr.libquery_ops": 2,
    "huntarr.libquery_stats": 2,
    "huntarr.libquery": 2,
    "huntarr.helpers": 2,
    "huntarr.helpers.library_remove": 2,
    # Layer 3 — external service clients (zero state/library orchestration)
    "huntarr.slskd_client": 3,
    "huntarr.prowlarr": 3,
    "huntarr.spotify": 3,
    "huntarr.spgql": 3,
    "huntarr.mb": 3,
    "huntarr.listenbrainz": 3,
    "huntarr.subsonic": 3,
    "huntarr.ytmusic_errors": 3,
    "huntarr.ytmusic_cookies": 3,
    "huntarr.ytdlp": 3,
    "huntarr.ytmusic_account": 3,
    "huntarr.ytmusic_search": 3,
    "huntarr.ytmusic_download": 3,
    # Layer 4 — orchestrators, sync engines, beets/library/download/recovery services
    "huntarr.spsync": 4,
    "huntarr.playlist_sync": 4,
    "huntarr.seeding": 4,
    "huntarr.reconcile": 4,
    "huntarr.hunting": 4,
    "huntarr.pipeline": 4,
    "huntarr.beetcmd": 4,
    "huntarr.beets_watcher": 4,
    "huntarr.beets_quarantine": 4,
    "huntarr.beets_scripts": 4,
    "huntarr.beetsops": 4,
    "huntarr.jobs": 4,
    "huntarr.job_finalizers": 4,
    "huntarr.libops": 4,
    "huntarr.downloads": 4,
    "huntarr.recovery": 4,
    "huntarr.count_backfill": 4,
    # Layer 5 — entrypoints & delivery (CLI, PID-1 scheduler, HTTP Web UI)
    "huntarr.__main__": 5,
    "huntarr.cli": 5,
    "huntarr.scheduler": 5,
    "huntarr.web": 5,
    "huntarr.web.context": 5,
    "huntarr.web.router": 5,
    "huntarr.web.cookies": 5,
    "huntarr.web.common": 5,
    "huntarr.web.server": 5,
    "huntarr.web.framing": 5,
    "huntarr.web.admission": 5,
    "huntarr.web.identity": 5,
    "huntarr.web.routes": 5,
    "huntarr.web.routes.artists": 5,
    "huntarr.web.routes.auth": 5,
    "huntarr.web.routes.automation": 5,
    "huntarr.web.routes.beets": 5,
    "huntarr.web.routes.core": 5,
    "huntarr.web.routes.discover": 5,
    "huntarr.web.routes.downloads": 5,
    "huntarr.web.routes.jobs": 5,
    "huntarr.web.routes.library": 5,
    "huntarr.web.routes.recovery": 5,
    "huntarr.web.routes.spotify": 5,
    "huntarr.web.routes.wants": 5,
    "huntarr.web.routes.ytmusic": 5,
}
