"""EKS Kubernetes version support-lifecycle classification.

Pure logic. This module makes no AWS calls and imports no AWS SDK, so the whole
lifecycle state machine can be exercised without credentials, a cluster, or a
network. The AWS-facing fetching lives in ``main.py``
(``_get_eks_supported_versions_sync``); this module only does date arithmetic
against whatever that fetch produced.

Two rules hold the module together:

1.  **One place decides severity, and one place decides dismissal expiry.** Both
    are derived from the same six-state partition below, so no caller has to
    re-derive either and no two callers can disagree.
2.  **Domain severity is not wire severity.** The states below produce
    ``critical`` / ``warning``. The frontend's ``PlatformAlertSeverity`` only
    accepts ``error`` / ``warning`` / ``info``, and an unmapped value does not
    fail the build -- it silently renders as an INFO chip. Callers must convert
    through :func:`to_wire_severity` before anything crosses to the browser.

See ``docs/designs/eks-version-support-alerts-and-upgrade.md`` section C.1 for
the state table this implements.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Union

# ---------------------------------------------------------------------------
# The single threshold. Section C.1 keys four of the six states to it, so it is
# defined once here rather than repeated at each call site.
# ---------------------------------------------------------------------------
SUPPORT_WARNING_DAYS = 30

# --- the six states --------------------------------------------------------
STATE_STANDARD = "standard"
STATE_STANDARD_ENDING = "standard_ending"
STATE_EXTENDED = "extended"
STATE_ENDING = "ending"
STATE_EXPIRED = "expired"
STATE_UNKNOWN = "unknown"

ALL_STATES = (
    STATE_STANDARD,
    STATE_STANDARD_ENDING,
    STATE_EXTENDED,
    STATE_ENDING,
    STATE_EXPIRED,
    STATE_UNKNOWN,
)

# --- severity, in the two vocabularies -------------------------------------
# Domain vocabulary, used inside Tesserak.
SEVERITY_CRITICAL = "critical"
SEVERITY_WARNING = "warning"

# Wire vocabulary, matching frontend/src/types/platform.ts PlatformAlertSeverity.
WIRE_ERROR = "error"
WIRE_WARNING = "warning"
WIRE_INFO = "info"

_DOMAIN_TO_WIRE: Dict[Optional[str], Optional[str]] = {
    SEVERITY_CRITICAL: WIRE_ERROR,
    SEVERITY_WARNING: WIRE_WARNING,
    None: None,
}

# AWS reports an unsupported version with this value in `versionStatus`.
AWS_STATUS_UNSUPPORTED = "UNSUPPORTED"


# ---------------------------------------------------------------------------
# Date normalisation
# ---------------------------------------------------------------------------
def _to_naive_utc(value: Union[datetime, str, int, float, None]) -> Optional[datetime]:
    """Normalise an AWS support date to a naive UTC datetime.

    Accepts the three shapes support dates actually arrive in:

    * an **aware** datetime -- what botocore returns for
      ``endOfStandardSupportDate``;
    * a **naive** datetime -- what a local clock or a test fixture produces.
      Naive is read as UTC, never as local time, so a test written in any
      timezone gets the same answer.
    * an **ISO-8601 string** -- what ``_get_eks_supported_versions_sync`` puts
      in the catalog after calling ``.isoformat()`` on a botocore datetime.

    Mixing the first two is the bug this function exists to prevent: subtracting
    an aware datetime from a naive one raises ``TypeError``, which in a dashboard
    alert builder takes out the whole response rather than one row.

    Returns ``None`` for anything missing or unparseable. Callers treat ``None``
    as "cannot classify" and fall through to :data:`STATE_UNKNOWN` rather than
    guessing at a date.
    """
    if value is None:
        return None

    if isinstance(value, datetime):
        parsed: Optional[datetime] = value
    elif isinstance(value, (int, float)):
        # Epoch seconds, as documented for endOfStandardSupportDate in the
        # DescribeClusterVersions response (the wire type is number).
        try:
            parsed = datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        # datetime.fromisoformat does not accept a trailing "Z" before Python
        # 3.11, and botocore emits exactly that on some code paths.
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None

    if parsed.tzinfo is None:
        # Naive: treat as UTC. Deliberately not astimezone(), which would
        # reinterpret it against the host's local zone.
        return parsed
    return parsed.astimezone(timezone.utc).replace(tzinfo=None)


def _utc_now() -> datetime:
    """Current time as naive UTC, matching :func:`_to_naive_utc`'s output."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso(value: Optional[datetime]) -> Optional[str]:
    """Render a normalised datetime back to an ISO-8601 UTC string."""
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc).isoformat()


def _days_between(later: Optional[datetime], earlier: Optional[datetime]) -> Optional[int]:
    """Whole days from ``earlier`` to ``later``. Negative when ``later`` has passed."""
    if later is None or earlier is None:
        return None
    delta = later - earlier
    # Floor division, so a date 10.5 days out reads as 10 days. That keeps the
    # 30-day window from pulling a date that is still comfortably ahead into the
    # warning band a day early, which rounding toward zero would do.
    return int(delta.total_seconds() // 86400)


# ---------------------------------------------------------------------------
# Severity mapping
# ---------------------------------------------------------------------------
def to_wire_severity(domain_severity: Optional[str]) -> Optional[str]:
    """Map a domain severity to the vocabulary the frontend accepts.

    ``critical`` becomes ``error`` -- ``SEVERITY_STYLES.error.label`` in the
    Dashboard is literally ``'CRITICAL'``, so the wire value already renders as
    the red chip. An unrecognised input is passed through unchanged rather than
    coerced to ``info``: an ``info`` chip on a cluster AWS is about to
    force-upgrade is a false statement, where an unstyled chip is at least
    visibly wrong.
    """
    if domain_severity is None:
        return None
    return _DOMAIN_TO_WIRE.get(domain_severity, domain_severity)


# ---------------------------------------------------------------------------
# The classifier
# ---------------------------------------------------------------------------
def _classify_dates(
    standard_end: Optional[datetime],
    extended_end: Optional[datetime],
    now: datetime,
) -> str:
    """Partition a cluster's support dates into one of the five dated states.

    The branches are mutually exclusive and ordered most-severe first, so no
    cluster can match two states.

    Note that ``extended`` and ``ending`` are both *past* standard support. They
    differ only in how close extended support's end is, because the two call for
    different messages: ``extended`` reports that the cluster is being billed at
    extended rates, while ``ending`` reports that AWS will force an upgrade on a
    known date. A cluster within :data:`SUPPORT_WARNING_DAYS` of extended end is
    ``ending`` even though it is also technically past standard support.
    """
    if extended_end is not None and now >= extended_end:
        return STATE_EXPIRED

    if extended_end is not None:
        days_to_extended = _days_between(extended_end, now)
        if days_to_extended is not None and days_to_extended <= SUPPORT_WARNING_DAYS:
            return STATE_ENDING

    if standard_end is not None and now >= standard_end:
        return STATE_EXTENDED

    if standard_end is not None:
        days_to_standard = _days_between(standard_end, now)
        if days_to_standard is not None and days_to_standard <= SUPPORT_WARNING_DAYS:
            return STATE_STANDARD_ENDING

    # Past standard end is handled above; a date in the future that is more than
    # the threshold away is simply healthy.
    if standard_end is None and extended_end is None:
        # No dates at all: the catalog entry exists but carries nothing usable.
        return STATE_UNKNOWN

    return STATE_STANDARD


def classify_version(
    cluster_version: Optional[str],
    catalog: Any,
    *,
    now: Optional[Union[datetime, str]] = None,
) -> Dict[str, Any]:
    """Classify one cluster's Kubernetes version against the fleet catalog.

    Args:
        cluster_version: The cluster's EKS-reported **Kubernetes minor version** --
            ``describe_cluster()["version"]``, e.g. ``"1.33"`` -- not
            ``platformVersion``, which is the separate EKS platform string
            (``"eks.53"``). ``main.py`` returns both as distinct fields. Passing
            ``platformVersion`` here matches no catalog entry and silently yields
            ``unknown``. Missing means ``unknown``.
        catalog: What ``_get_eks_supported_versions_sync`` returned. Either the
            full payload dict (with a ``versions`` list) or a bare list of
            version entries. A payload carrying ``"degraded": True`` -- meaning
            the paginator failed partway -- yields ``unknown`` for every
            cluster, because a partial catalog cannot tell a healthy version
            from one missing off the end of a truncated page.
        now: Injectable clock for tests. Defaults to the current time. Aware and
            naive both accepted; both are normalised to naive UTC.

    Returns:
        A dict with ``state``, ``severity`` (domain), ``wireSeverity``,
        ``endOfStandardSupport``, ``endOfExtendedSupport``,
        ``daysToStandardEnd``, ``daysToExtendedEnd``, ``dismissable`` and
        ``dismissalExpiresAt``.

    ``state`` is ``unknown`` -- with **no severity** -- when the version is
    absent from the catalog. That is deliberate: a critical saying "we could not
    read the catalog" is a false critical about the customer's cluster, gets
    dismissed on sight, and takes the genuine alerts down with it. The
    fleet-level ``catalog_unavailable`` alert covers that case instead.
    """
    now_dt = _to_naive_utc(now)
    if now_dt is None:
        now_dt = _utc_now()

    entries, degraded = _catalog_entries(catalog)

    entry: Optional[Mapping[str, Any]] = None
    if not degraded and cluster_version and entries:
        for candidate in entries:
            if str(candidate.get("version") or "").strip() == str(cluster_version).strip():
                entry = candidate
                break

    if degraded or entry is None:
        return _result(
            cluster_version,
            STATE_UNKNOWN,
            None,
            None,
            now_dt,
            status=None,
        )

    status = str(entry.get("status") or "").strip().upper()
    standard_end = _to_naive_utc(entry.get("endOfStandardSupport"))
    extended_end = _to_naive_utc(entry.get("endOfExtendedSupport"))

    if status == AWS_STATUS_UNSUPPORTED:
        state = STATE_EXPIRED
    elif standard_end is None and extended_end is None:
        state = STATE_UNKNOWN
    else:
        state = _classify_dates(standard_end, extended_end, now_dt)

    return _result(cluster_version, state, standard_end, extended_end, now_dt, status=status)


def _catalog_entries(catalog: Any) -> "tuple[List[Mapping[str, Any]], bool]":
    """Pull the version list and the degraded flag out of either catalog shape."""
    if catalog is None:
        return [], False

    if isinstance(catalog, Mapping):
        degraded = bool(catalog.get("degraded"))
        raw = catalog.get("versions")
        if raw is None:
            return [], degraded
        entries: Sequence[Any] = raw
    elif isinstance(catalog, (list, tuple)):
        degraded = False
        entries = catalog
    else:
        return [], False

    return [e for e in entries if isinstance(e, Mapping)], degraded


def _result(
    cluster_version: Optional[str],
    state: str,
    standard_end: Optional[datetime],
    extended_end: Optional[datetime],
    now: datetime,
    status: Optional[str],
) -> Dict[str, Any]:
    """Assemble the classifier's return value, deriving severity and expiry."""
    severity, dismissable, dismiss_expires = _state_policy(state, standard_end, extended_end)
    return {
        "version": cluster_version,
        "state": state,
        "severity": severity,
        "wireSeverity": to_wire_severity(severity),
        "endOfStandardSupport": _iso(standard_end),
        "endOfExtendedSupport": _iso(extended_end),
        "daysToStandardEnd": _days_between(standard_end, now),
        "daysToExtendedEnd": _days_between(extended_end, now),
        "versionStatus": status,
        "dismissable": dismissable,
        "dismissalExpiresAt": _iso(dismiss_expires),
    }


def _state_policy(
    state: str,
    standard_end: Optional[datetime],
    extended_end: Optional[datetime],
) -> "tuple[Optional[str], bool, Optional[datetime]]":
    """Return ``(domain severity, dismissable, dismissal expiry)`` for a state.

    A dismissal expires with the thing it suppresses. A ``standard_ending``
    alert suppresses *standard* support, so it expires when standard support
    ends. An ``extended`` or ``ending`` alert suppresses *extended* support,
    which does not end until ``endOfExtendedSupport`` -- keying those to the
    standard date would make them undismissable, since the alert only fires
    after that date has passed and a dismissal written against it would already
    be expired on the next read.
    """
    if state == STATE_STANDARD:
        return None, False, None

    if state == STATE_UNKNOWN:
        return None, False, None

    if state == STATE_STANDARD_ENDING:
        return SEVERITY_WARNING, True, standard_end

    if state in (STATE_EXTENDED, STATE_ENDING):
        return SEVERITY_CRITICAL, True, extended_end

    if state == STATE_EXPIRED:
        # Undismissable on purpose. Past the 26-month lifecycle AWS
        # force-upgrades the control plane, so "no fix required" is not a
        # judgement the product can honestly record on the customer's behalf.
        # Acknowledgement covers "we know, we're handling it" without asserting
        # something the lifecycle makes untrue.
        return SEVERITY_CRITICAL, False, None

    # Unreachable for the six declared states; treated as unknown rather than
    # silently escalating.
    return None, False, None