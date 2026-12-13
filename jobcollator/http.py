import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

USER_AGENT = (
    "JobCollator/1.0 (personal job-search aggregator; "
    "contact: mattiashag@gmail.com; respects robots.txt)"
)


# Longest single wait between retries, in seconds. A 429's Retry-After header
# is honoured up to this cap: urllib3 would otherwise sleep for whatever the
# server asks, and on 2026-11-20 a run hung for 6 hours until GitHub
# cancelled it.
MAX_RETRY_WAIT = 60


class CappedRetry(Retry):
    def get_retry_after(self, response):
        retry_after = super().get_retry_after(response)
        if retry_after is None:
            return None
        return min(retry_after, MAX_RETRY_WAIT)


def new_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "en"})

    # Several ATS platforms (Workday in particular) sit behind Cloudflare,
    # which occasionally answers a burst of sequential requests to different
    # tenants — normal for this tool, since it visits many companies per run
    # — with a transient 502 that a plain retry a moment later sails through.
    # Retry automatically so a single flaky response doesn't fail a whole
    # company's collection.
    retry = CappedRetry(
        total=4,
        backoff_factor=1.5,
        backoff_max=MAX_RETRY_WAIT,
        status_forcelist=[429, 502, 503, 504],
        allowed_methods=["GET", "POST"],
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)

    return session
