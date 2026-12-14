"""Refresh service phase: _FetchMixin."""

from app.platform.errors import UpstreamError
from app.platform.logging.logger import logger
from .models import QuotaWindow
from .quota_defaults import (
    supported_mode_ids,
    supports_mode,
)


class _FetchMixin:
    async def _fetch_all_quotas(
        self, token: str, pool: str, *, bootstrap: bool = False
    ) -> dict[int, QuotaWindow] | None:
        """Fetch quota windows for every mode supported by *pool*.

        Examples:
          - basic -> fast
          - super -> auto / fast / expert / grok_4_3
          - heavy -> auto / fast / expert / heavy / grok_4_3
        """
        try:
            from app.dataplane.reverse.protocol.xai_usage import (
                fetch_all_quotas,
                fetch_imagine_quota_group,
            )

            mode_ids = supported_mode_ids(pool)
            if bootstrap:
                # Bootstrap refreshes need entitlement probes even when the
                # current local image is basic. If auto is flaky, expert/heavy
                # windows still provide enough signal to avoid a sticky
                # misclassification.
                mode_ids = tuple(dict.fromkeys((0, 2, 3, 4, *mode_ids)))
            windows = await fetch_all_quotas(token, mode_ids)
            imagine_windows = await fetch_imagine_quota_group(token)
            if windows is None:
                return imagine_windows
            if imagine_windows:
                windows.update(imagine_windows)
            return windows
        except UpstreamError:
            raise
        except Exception as exc:
            logger.debug(
                "account quota fetch failed: token={}... pool={} error={}",
                token[:10],
                pool,
                exc,
            )
            return None

    async def _fetch_mode_quota(
        self, token: str, pool: str, mode_id: int
    ) -> QuotaWindow | None:
        """Fetch a single mode quota window."""
        if not supports_mode(pool, mode_id):
            logger.debug(
                "account mode quota fetch skipped: token={}... pool={} mode_id={} reason=unsupported_mode",
                token[:10],
                pool,
                mode_id,
            )
            return None

        try:
            from app.dataplane.reverse.protocol.xai_usage import fetch_mode_quota

            return await fetch_mode_quota(token, mode_id)
        except UpstreamError:
            raise
        except Exception as exc:
            logger.debug(
                "account mode quota fetch failed: token={}... pool={} mode_id={} error={}",
                token[:10],
                pool,
                mode_id,
                exc,
            )
            return None

    async def _fetch_imagine_quota(
        self, token: str
    ) -> dict[int, QuotaWindow] | None:
        try:
            from app.dataplane.reverse.protocol.xai_usage import fetch_imagine_quota_group

            return await fetch_imagine_quota_group(token)
        except UpstreamError:
            raise
        except Exception as exc:
            logger.debug(
                'account imagine quota fetch failed: token={}... error={}',
                token[:10],
                exc,
            )
            return None
