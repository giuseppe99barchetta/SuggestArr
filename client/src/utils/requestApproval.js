// Mirrors requires_request_approval() in api_service/services/seer/seer_client.py,
// so every page agrees on whether suggestions wait for a review.

function asBool(value) {
  if (typeof value === 'string') return ['true', '1', 'yes', 'on'].includes(value.trim().toLowerCase());
  return Boolean(value);
}

/**
 * Whether a job's suggestions wait for approval: `manual` always does, `automatic`
 * never does, and `inherit` (or no mode) follows the global REQUIRE_REQUEST_APPROVAL.
 */
export function jobRequiresApproval(job, globalDefault) {
  const mode = job?.delivery_mode || 'inherit';
  if (mode === 'manual') return true;
  if (mode === 'automatic') return false;
  return asBool(globalDefault);
}

/**
 * Whether any job sends suggestions to the approval queue, from a GET /api/jobs response body.
 */
export function approvalEnabled(jobsResponse) {
  const globalDefault = jobsResponse?.request_approval_default;
  return (jobsResponse?.jobs || []).some(job => jobRequiresApproval(job, globalDefault));
}


/** Split decision ids into requests the workflow endpoints accept (at most 100 ids each). */
export function chunkIds(ids, size = 100) {
  const chunks = [];
  for (let start = 0; start < ids.length; start += size) chunks.push(ids.slice(start, start + size));
  return chunks;
}

// Per browser, like the theme: on unless turned off from the reject dialog or My profile.
export const CONFIRM_REJECT_KEY = 'suggestarr_confirm_reject';

/** Whether rejecting a single request asks first. Unreadable storage keeps asking. */
export function confirmsReject(storage = globalThis.localStorage) {
  try {
    return storage?.getItem(CONFIRM_REJECT_KEY) !== 'off';
  } catch {
    return true;
  }
}

/** Turn the single-reject confirmation on or off for this browser. */
export function setConfirmsReject(on, storage = globalThis.localStorage) {
  try {
    if (on) storage?.removeItem(CONFIRM_REJECT_KEY);
    else storage?.setItem(CONFIRM_REJECT_KEY, 'off');
  } catch {
    // Without storage the choice lasts only for this visit.
  }
}
