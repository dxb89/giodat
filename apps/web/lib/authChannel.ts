// How a "sign in again" popup tells the page with paused uploads that the new
// session cookie is in place (window.opener message, or BroadcastChannel when
// the sign-in happened in a separate tab with no opener).
// both names: an open tab and its popup must agree across a deploy
export const SIGNED_IN_MESSAGE = "giodat:signed-in";
export const AUTH_CHANNEL = "giodat-auth";
/** Login page in re-auth mode: shows the form even with an (expired) session, then lands on /signed-in. */
export const REAUTH_URL = "/login?expired=1&next=%2Fsigned-in";
