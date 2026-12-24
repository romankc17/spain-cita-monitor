"""Conservative endpoint reliability tracking for the availability scheduler."""

QUARANTINE_MS = 30 * 60 * 1000
MAX_QUARANTINE_MS = 6 * 60 * 60 * 1000
SUCCESS_WINDOW_MS = 60 * 60 * 1000
RELIABILITY_FIELDS = ('consecutiveCheckFailures', 'lastFailedAttemptAt', 'quarantineUntil')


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
              and 'the ICP tab was closed' not in message)
    successful = (status.get('kind') in {'no_slots', 'clave_only', 'possible_slots'}
                  and (status.get('lastCheck') or 0) > (previous.get('lastCheck') or 0)
                  and (status.get('lastCheck') or 0) >= attempt > 0)
    if successful:
        reliability.update(consecutiveCheckFailures=0, quarantineUntil=0)
    elif failed:
        reliability['lastFailedAttemptAt'] = failed_attempt
        reliability['consecutiveCheckFailures'] += 1
        duration = quarantine_duration_ms(reliability['consecutiveCheckFailures'])
        if duration:
            reliability['quarantineUntil'] = max(reliability['quarantineUntil'], now + duration)
    if status.get('quarantineResetAt', 0) > previous.get('quarantineResetAt', 0):
        reliability.update(consecutiveCheckFailures=0, lastFailedAttemptAt=0, quarantineUntil=0)
    result = {**status, **reliability}
    if reliability['quarantineUntil'] > now:
        result['retryAt'] = max(result.get('retryAt') or 0, reliability['quarantineUntil'])
    return result
