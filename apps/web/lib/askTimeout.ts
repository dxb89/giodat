// How long the user app waits for ask (ASK_TIMEOUT_MS, read at runtime on the server). It must stay above the API's
// LLM_TIMEOUT_S, so a slow answer arrives as the answer or the API's 503, never as a timeout here
// (test_deploy_config.py checks the order; a local model's overlay sets 120 s).
export const ASK_TIMEOUT_DEFAULT_MS = 45_000;

/** Whole milliseconds written as plain digits; anything else ("120s", "1e5", "-5", "0") is the default. */
export function askTimeoutMs(value: string | undefined): number {
  return value !== undefined && /^[1-9]\d*$/.test(value) ? Number(value) : ASK_TIMEOUT_DEFAULT_MS;
}
