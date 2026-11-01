# Glossary

Domain language for searchsvc. Definitions only: how things are built lives in
the code, `CLAUDE.md` and `docs/`.

## Sign-in session

The period after someone signs in to the user app or the admin console during
which the app acts for them without asking them to sign in again. It ends when
they sign out, or after 8 hours at most, whichever comes first; within it, their
access is renewed quietly. When a session ends, the person signs in again and
lands back where they were.

_Avoid:_ "login" for the period (a login is the act of signing in), "token" (a
token is one short-lived credential inside a session, not the session itself).
