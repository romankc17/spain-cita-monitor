"""Conservative endpoint reliability tracking for the availability scheduler."""

QUARANTINE_MS = 30 * 60 * 1000
MAX_QUARANTINE_MS = 6 * 60 * 60 * 1000
SUCCESS_WINDOW_MS = 60 * 60 * 1000
RELIABILITY_FIELDS = ('consecutiveCheckFailures', 'lastFailedAttemptAt', 'quarantineUntil')
RATE_LIMIT_PREFIX = 'Monitoring paused: ICP returned 429 Too Many Requests'
RATE_LIMIT_QUARANTINE_MS = 30 * 60 * 1000
FORBIDDEN_PREFIX = 'Monitoring paused: ICP rejected access (HTTP 403 Forbidden)'
DIRECT_CHECK_BLOCKED_PREFIX = 'Monitoring paused: ICP rejected the direct availability request.'
DIRECT_CHECK_BLOCKED = DIRECT_CHECK_BLOCKED_PREFIX + ' Recovery is scheduled.'
SITE_REJECTION_PREFIXES = (
    'Monitoring paused: ICP rejected access',
    'Monitoring paused: ICP returned an access-denied page',
    DIRECT_CHECK_BLOCKED_PREFIX,
)


def site_rejection(message):
    """Return True when the ICP site, not the proxy endpoint, rejected the request."""
    return message.startswith(SITE_REJECTION_PREFIXES) and not message.startswith(FORBIDDEN_PREFIX)


def quarantine_duration_ms(failures):
    if failures < 3:
        return 0
    return min(MAX_QUARANTINE_MS, QUARANTINE_MS * 2 ** min(failures - 3, 4))


def quarantine_deadline(status):
    """Upgrade a saved failure streak without sliding its deadline on restart."""
    saved = status.get('quarantineUntil') or 0
    duration = quarantine_duration_ms(status.get('consecutiveCheckFailures', 0))
    failed_at = status.get('lastFailedAttemptAt') or 0
    return max(saved, failed_at + duration) if duration and failed_at else saved


def recently_successful(status, now):
    return (now - SUCCESS_WINDOW_MS < (status.get('lastCheck') or 0) <= now
            and status.get('checks', 0) > 0
            and not status.get('consecutiveCheckFailures', 0)
            and not (status.get('kind') == 'attention'
                     and status.get('message', '').startswith('Monitoring paused:')))


def track_reliability(previous, status, now):
    reliability = {key: previous.get(key, 0) for key in RELIABILITY_FIELDS}
    attempt = previous.get('lastAttemptAt') or 0
    failed_attempt = 0
    if previous.get('pendingAt'):
        failed_attempt = attempt
    elif previous.get('preparingAt'):
        failed_attempt = previous.get('lastPreparationAt') or 0
    message = status.get('message', '')
    # Count one terminal flow failure per granted attempt. Local browser,
    # applicant and bridge errors are not evidence against a proxy endpoint.
    failed = (status.get('kind') == 'attention' and not status.get('pendingAt') and not status.get('preparingAt')
              and failed_attempt > reliability['lastFailedAttemptAt']
              and failed_attempt >= (previous.get('lastStart') or 0)
              and message.startswith('Monitoring paused:')
              and 'local applicant bridge' not in message
              and 'saved applicant' not in message
              and 'browser state' not in message
              and 'local direct-check setup' not in message
              and 'local API result' not in message
              and 'local result display' not in message
              and 'the ICP tab was closed' not in message
              # ICP site blocks (403/access denied) reflect the site, not the exit proxy.
              # Rate limits (429) are handled separately as endpoint failures.
              and not site_rejection(message))
    successful = (status.get('kind') in {'no_slots', 'clave_only', 'possible_slots'}
                  and (status.get('lastCheck') or 0) > (previous.get('lastCheck') or 0)
                  and (status.get('lastCheck') or 0) >= attempt > 0)
    if successful:
        reliability.update(consecutiveCheckFailures=0, quarantineUntil=0)
    elif failed:
        reliability['lastFailedAttemptAt'] = failed_attempt
        reliability['consecutiveCheckFailures'] += 1
        # A 429 or 403 is the exit IP being throttled or blocked: quarantine that proxy right away.
        if message.startswith((RATE_LIMIT_PREFIX, FORBIDDEN_PREFIX)):
            duration = max(RATE_LIMIT_QUARANTINE_MS,
                           quarantine_duration_ms(reliability['consecutiveCheckFailures']))
        else:
            duration = quarantine_duration_ms(reliability['consecutiveCheckFailures'])
        if duration:
            reliability['quarantineUntil'] = max(reliability['quarantineUntil'], now + duration)
    if status.get('quarantineResetAt', 0) > previous.get('quarantineResetAt', 0):
        reliability.update(consecutiveCheckFailures=0, lastFailedAttemptAt=0, quarantineUntil=0)
    result = {**status, **reliability}
    if reliability['quarantineUntil'] > now:
        result['retryAt'] = max(result.get('retryAt') or 0, reliability['quarantineUntil'])
    return result
