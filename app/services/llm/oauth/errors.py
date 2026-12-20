"""The one exception type of the sign-in package and the sentences users read.

Every message names the cause and the next step in plain words, never a
status code, a protocol term, a token or an exception class.
"""

from __future__ import annotations

from typing import Final

SIGN_IN: Final = "Sign in with ChatGPT on the Settings page to use your ChatGPT plan."
CONSENT: Final = (
    "ChatGPT plan usage was not allowed for Trading Copilot. Sign in with ChatGPT again "
    "and allow plan usage."
)
SIGN_IN_AGAIN: Final = (
    "ChatGPT ended this sign-in. Sign in with ChatGPT again on the Settings page."
)
UNREADABLE: Final = (
    "The saved ChatGPT sign-in could not be read. Sign in with ChatGPT again on the Settings page."
)
LOOPBACK_ONLY: Final = (
    "Sign in with ChatGPT can only start from a browser on the computer running Trading "
    "Copilot. Open the app at http://127.0.0.1 on that computer and try again."
)
START_FAILED: Final = "The ChatGPT sign-in could not start. Try again."
LISTENER_FAILED: Final = (
    "Trading Copilot could not open a local port for the ChatGPT sign-in. Close other programs "
    "that are signing in to ChatGPT and try again."
)
EXPIRED: Final = "The ChatGPT sign-in expired before it finished. Start again."
CANCELLED: Final = "Sign-in cancelled."
NOT_APPROVED: Final = "ChatGPT sign-in was not approved. You can start again from Settings."
REGISTRATION_INCOMPLETE: Final = (
    "ChatGPT did not finish registering Trading Copilot. Start the sign-in again."
)
REGISTRATION_MISMATCH: Final = (
    "ChatGPT answered for a different Trading Copilot registration. Start the sign-in again."
)
REGISTRATION_REFUSED: Final = (
    "ChatGPT no longer accepts this app's registration. Sign out, forget the saved account and "
    "sign in again."
)
EXCHANGE_FAILED: Final = "ChatGPT could not finish this sign-in. Start again."
INCOMPLETE: Final = "ChatGPT returned an incomplete sign-in. Start again."
UNVERIFIED: Final = (
    "ChatGPT's account details could not be verified. Nothing was changed. Start the sign-in again."
)
DIFFERENT_ACCOUNT: Final = (
    "ChatGPT returned a different account from the one saved here. Nothing was changed. To "
    "switch accounts, sign out and forget the saved account first."
)
CHANGED_DURING: Final = (
    "The saved ChatGPT sign-in changed while this sign-in was in progress. Start again."
)
UNREACHABLE: Final = (
    "Trading Copilot could not reach ChatGPT. Check this computer's internet connection and try "
    "again; the saved sign-in is kept."
)
KEYS_UNAVAILABLE: Final = (
    "ChatGPT's account keys are unavailable right now. Try again later; the saved sign-in is kept."
)
RENEW_LATER: Final = (
    "ChatGPT could not renew access right now. Try again shortly; the saved sign-in is kept."
)
RENEW_NOT_YET: Final = "ChatGPT is not ready to renew access yet. Try again in a minute."
RENEW_UNVERIFIED: Final = (
    "ChatGPT's renewed sign-in could not be verified. Sign in with ChatGPT again on the "
    "Settings page."
)
SLOW: Final = "ChatGPT is taking too long to answer. Try again shortly."
SAVE_FAILED: Final = "Trading Copilot could not save the ChatGPT sign-in. Try again."
BUSY: Final = (
    "Another Trading Copilot process is updating the ChatGPT sign-in. Try again in a moment."
)
FOREIGN_ISSUER: Final = (
    "The saved ChatGPT sign-in belongs to a different sign-in server (a test setup), so it is "
    "not used here. Forget the saved account on the Settings page before signing in."
)
NOT_CONFIGURED: Final = "The ChatGPT sign-in is not ready yet. Reload the page and try again."
UNEXPECTED: Final = "The ChatGPT sign-in failed unexpectedly. Try again."

PAGE_FINISHING: Final = (
    "Trading Copilot is finishing your ChatGPT sign-in. You can close this tab and return to "
    "the app."
)
PAGE_DENIED: Final = (
    "ChatGPT sign-in was not approved. You can close this tab and return to Trading Copilot."
)
PAGE_INVALID: Final = (
    "This sign-in link is not valid or has expired. Return to Trading Copilot and start the "
    "sign-in again."
)

REVOKED: Final = "ChatGPT is signed out and this app's access to your plan was revoked."
NOT_REVOKED: Final = (
    "ChatGPT is signed out here, but ChatGPT did not confirm that this app's access was revoked. "
    "Remove Trading Copilot's access in your ChatGPT settings as well."
)
NOTHING_TO_SIGN_OUT: Final = "ChatGPT was not signed in."
ACCOUNT_FORGOTTEN: Final = "The saved ChatGPT account was removed from Trading Copilot."

_TRANSIENT: Final = frozenset(
    {
        UNREACHABLE,
        KEYS_UNAVAILABLE,
        RENEW_LATER,
        RENEW_NOT_YET,
        SLOW,
        SAVE_FAILED,
        UNEXPECTED,
        BUSY,
    }
)

# Why the saved tokens were cleared without the user signing out; kept in the
# record so the Settings panel can say so instead of silently showing
# "Not signed in".
ENDED_REFUSED: Final = "refused"
ENDED_UNVERIFIED: Final = "unverified"
ENDED_REASONS: Final = {ENDED_REFUSED: SIGN_IN_AGAIN, ENDED_UNVERIFIED: RENEW_UNVERIFIED}


class OAuthError(RuntimeError):
    """A sign-in operation failed; ``str()`` is the sentence shown to the user."""

    @property
    def transient(self) -> bool:
        """Whether the same call may succeed later (network, server or storage trouble)."""
        return str(self) in _TRANSIENT


class TransientAuthError(OAuthError):
    """A sign-in exists but cannot hand out a token right now (network, issuer, storage).

    Raised by :func:`app.services.llm.oauth.get_access_token` instead of
    returning None, so callers never mistake a short outage for "not signed
    in" (which would move work to the paid API key).
    """
