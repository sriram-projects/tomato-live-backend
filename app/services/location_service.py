"""M3 Rider Location Store using Redis GEO with an in-memory Haversine fallback."""

from __future__ import annotations

import math
import threading
import time
from datetime import datetime, timezone

from app.cache import cache
from app.config import settings

REDIS_GEO_KEY = "tomato:riders:geo"
REDIS_LAST_SEEN_PREFIX = "tomato:rider:last_seen:"
EARTH_RADIUS_KM = 6371.0088


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance between two WGS84 coordinates in kilometers."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lng2 - lng1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    )
    return 2.0 * EARTH_RADIUS_KM * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


class LocationStore:
    """Tracks live rider coordinates and liveness (online if seen within 60s)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # rider_id -> (lat, lng, last_seen_epoch)
        self._memory: dict[str, tuple[float, float, float]] = {}

    def _is_online(self, last_seen_epoch: float, now: float | None = None) -> bool:
        current = time.time() if now is None else now
        return (current - last_seen_epoch) <= settings.rider_offline_seconds

    def update_rider_location(self, rider_id: str, lat: float, lng: float) -> datetime:
        """Store rider's latest coordinates and refresh last_seen timestamp."""
        now_ts = time.time()
        redis_client = cache.redis_client
        if redis_client is not None:
            pipe = redis_client.pipeline()
            # Redis GEOADD expects (longitude, latitude, member)
            pipe.geoadd(REDIS_GEO_KEY, (lng, lat, rider_id))
            pipe.set(f"{REDIS_LAST_SEEN_PREFIX}{rider_id}", str(now_ts))
            pipe.execute()
        else:
            with self._lock:
                self._memory[rider_id] = (lat, lng, now_ts)

        return datetime.fromtimestamp(now_ts, tz=timezone.utc)

    def get_rider_location(
        self, rider_id: str, require_online: bool = False
    ) -> tuple[float, float, float] | None:
        """Return (lat, lng, last_seen_epoch) for a rider, or None if unavailable/offline."""
        redis_client = cache.redis_client
        if redis_client is not None:
            pos = redis_client.geopos(REDIS_GEO_KEY, rider_id)
            if not pos or pos[0] is None:
                return None
            lng, lat = pos[0]
            raw_ts = redis_client.get(f"{REDIS_LAST_SEEN_PREFIX}{rider_id}")
            if raw_ts is None:
                return None
            last_seen = float(raw_ts)
            if require_online and not self._is_online(last_seen):
                return None
            return float(lat), float(lng), last_seen

        with self._lock:
            entry = self._memory.get(rider_id)
        if entry is None:
            return None
        lat, lng, last_seen = entry
        if require_online and not self._is_online(last_seen):
            return None
        return lat, lng, last_seen

    def find_nearby_online_riders(
        self,
        lat: float,
        lng: float,
        radius_km: float | None = None,
    ) -> list[tuple[str, float]]:
        """Return [(rider_id, distance_km)] sorted nearest-first, excluding offline riders."""
        search_radius = settings.dispatch_radius_km if radius_km is None else radius_km
        now_ts = time.time()
        redis_client = cache.redis_client

        if redis_client is not None:
            matches = redis_client.geosearch(
                REDIS_GEO_KEY,
                longitude=lng,
                latitude=lat,
                radius=search_radius,
                unit="km",
                sort="ASC",
                withdist=True,
            )
            if not matches:
                return []

            rider_ids = [str(m[0]) for m in matches]
            last_seen_vals = redis_client.mget(
                [f"{REDIS_LAST_SEEN_PREFIX}{rid}" for rid in rider_ids]
            )
            online: list[tuple[str, float]] = []
            for (rid, dist), raw_ts in zip(matches, last_seen_vals):
                if raw_ts is None:
                    continue
                if self._is_online(float(raw_ts), now=now_ts):
                    online.append((str(rid), float(dist)))
            return online

        with self._lock:
            snapshot = list(self._memory.items())

        candidates: list[tuple[str, float]] = []
        for rider_id, (r_lat, r_lng, last_seen) in snapshot:
            if not self._is_online(last_seen, now=now_ts):
                continue
            dist = haversine_km(lat, lng, r_lat, r_lng)
            if dist <= search_radius:
                candidates.append((rider_id, dist))

        candidates.sort(key=lambda item: item[1])
        return candidates


location_store = LocationStore()
