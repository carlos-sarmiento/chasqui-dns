# Security Policy

## Reporting a vulnerability

Please report security problems privately through GitHub's private
vulnerability reporting: open the repository's **Security** tab and choose
**Report a vulnerability**. Do not open a public issue for a security problem.

Include what you found, how to reproduce it, and the version or commit you
tested. You will get a reply once the report has been read.

## Supported versions

Only the latest commit on `main` receives fixes.

## Deployment notes

- The API key in `auth.api_key` is the only thing that stops anyone who can
  reach the API port from publishing DNS records. Use a long random value,
  keep the API port on a trusted network, and put TLS in front of it.
- `listen.trusted_proxies` and `auth.browser` trust identity headers from the
  listed proxies. List only proxies that set those headers themselves and strip
  any the client sends.
- The sidecar needs read access to the Docker socket, which is equivalent to
  root on the host. Mount it read-only and run the sidecar only on hosts you
  control.
