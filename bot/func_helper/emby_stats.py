"""FYMS statistics adapter; never sends client-supplied SQL to the server."""

from datetime import datetime, timedelta, timezone
from ipaddress import ip_address as parse_ip_address
from uuid import UUID

from bot import LOGGER


BEIJING = timezone(timedelta(hours=8))


class PlaybackStatsMixin:
    @staticmethod
    def _stats_window(days=None, end_date=None):
        if days is None:
            return {"period": "all", "timezone": "Asia/Shanghai"}
        days = int(days)
        if days <= 0:
            raise ValueError("days must be positive")
        end = end_date or datetime.now(BEIJING)
        if end.tzinfo is None:
            end = end.replace(tzinfo=BEIJING)
        end = end.astimezone(BEIJING).replace(microsecond=0)
        return {
            "from": (end - timedelta(days=days)).isoformat(),
            "to": end.isoformat(),
            "timezone": "Asia/Shanghai",
        }

    @staticmethod
    def _stats_local_time(value):
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(BEIJING)

    async def _stats_get(self, endpoint, params):
        result = await self._request("GET", endpoint, params=params)
        if not result.success:
            raise RuntimeError(f"{endpoint}: {result.error}")
        return result.data

    async def _playback_clients(self, params):
        # Fetch every page; audit results must not silently stop at the first 200 rows.
        rows = []
        params = dict(params, offset=0, limit=200)
        while True:
            data = await self._stats_get("/emby/Stats/PlaybackClients", params)
            rows.extend(data["items"])
            if not data["has_more"]:
                return rows
            params["offset"] += len(data["items"])

    async def emby_cust_commit(self, emby_id=None, days=7, method=None):
        """Preserve the old method's row layout without submitting custom SQL."""
        try:
            rows = await self._stats_get("/emby/Stats/UserActivity", self._stats_window(days))
            if method == "sp":
                rows.sort(key=lambda row: (-row["total_play_time"], row["user_id"]))
                return [[row["user_name"], row["total_play_time"]] for row in rows]
            user_id = str(UUID(emby_id))
            for row in rows:
                if row["user_id"] == user_id:
                    last_seen = self._stats_local_time(row["last_seen"])
                    return [[last_seen.strftime("%Y-%m-%d %H:%M:%S"), row["total_play_time"] // 60]]
            return []
        except Exception as exc:
            LOGGER.error(f"FYMS user activity query failed: {exc}")
            return None

    async def get_emby_report(self, types="Movie", emby_id=None, days=7, end_date=None, limit=10):
        try:
            params = self._stats_window(days, end_date)
            params.update(item_type=types, limit=int(limit))
            if emby_id:
                params["user_id"] = str(UUID(emby_id))
            data = await self._stats_get("/emby/Stats/MediaRanking", params)
            return True, [
                [row["user_id"], row["item_id"], row["item_type"], row["name"],
                 row["play_count"], row["total_duration"]]
                for row in data["items"]
            ]
        except Exception as exc:
            LOGGER.error(f"FYMS media ranking query failed: {exc}")
            return False, str(exc)

    async def get_emby_userip(self, emby_id):
        try:
            params = self._stats_window()
            params["user_id"] = str(UUID(emby_id))
            rows = await self._playback_clients(params)
            return True, [[row["device_name"], row["client_name"], row["client_ip"]] for row in rows]
        except Exception as exc:
            LOGGER.error(f"FYMS user devices query failed: {exc}")
            return False, str(exc)

    async def _audit_playback_clients(self, filter_name, value, days):
        try:
            if not value or not value.strip():
                raise ValueError("search value is required")
            params = self._stats_window(days)
            params[filter_name] = value.strip()
            rows = await self._playback_clients(params)
            return True, [
                {
                    "UserId": row["user_id"],
                    "Username": row["user_name"],
                    "DeviceName": row["device_name"],
                    "ClientName": row["client_name"],
                    "RemoteAddress": row["client_ip"],
                    "LastActivity": self._stats_local_time(row["last_activity"]).isoformat(),
                    "ActivityCount": row["activity_count"],
                }
                for row in rows
            ]
        except Exception as exc:
            LOGGER.error(f"FYMS playback audit query failed: {exc}")
            return False, str(exc)

    async def get_users_by_ip(self, ip_address, days=None):
        try:
            value = str(parse_ip_address(ip_address))
        except ValueError:
            return False, "Invalid IP address"
        return await self._audit_playback_clients("client_ip", value, days)

    async def get_users_by_device_name(self, device_name, days=None):
        return await self._audit_playback_clients("device_contains", device_name, days)

    async def get_users_by_client_name(self, client_name, days=None):
        return await self._audit_playback_clients("client_contains", client_name, days)

    async def get_emby_user_devices(self, offset=0, limit=20):
        try:
            params = self._stats_window()
            params.update(offset=int(offset), limit=int(limit))
            data = await self._stats_get("/emby/Stats/DeviceRanking", params)
            rows = [[row["user_name"], row["device_count"], row["ip_count"]] for row in data["items"]]
            return True, rows, offset > 0, data["has_more"]
        except Exception as exc:
            LOGGER.error(f"FYMS device ranking query failed: {exc}")
            return False, [], False, False
