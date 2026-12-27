# Security policy

## Upgrade to 2.6.2 or later

On Uvicorn, all versions before 2.6.2 could carry a user's context and trace ID
into a later request on the same connection. A proxy may reuse that connection
for different users. Update your dependency and lockfile, then redeploy every
worker. For pip, run `python -m pip install --upgrade "fastapi-observer>=2.6.2"`.

Check that each deployment reports 2.6.2 or later with
`python -c "import fastapiobserver as obs; print(obs.__version__)"`.
Review past logs for incorrect user attribution or exposed fields. If you
used `get_user_context()` for access decisions, compare them with your
authentication records. See the [2.6.2 release notes](https://github.com/Vitaee/FastapiObserver/releases/tag/v2.6.2)
for the conditions and changes to logging.

## Supported versions

Security fixes go into the latest minor release. Upgrade to the newest `fastapi-observer` on PyPI to receive them.

| Version | Supported |
|---|---|
| 2.6.x | Yes |
| 2.5.x and earlier | No |

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub: open the repository's **Security** tab and choose **Report a vulnerability**. Do not open a public issue.

Include the affected version, your configuration (for example which `SecurityPolicy` preset and extras you use), and steps or a small app that reproduces the problem.

You can expect an acknowledgement within a few days. Confirmed issues are fixed in a new release, and the fix is listed under **Security** in [CHANGELOG.md](CHANGELOG.md).

## Scope

Reports are especially welcome for:

- data that bypasses redaction (`SecurityPolicy`, presets, allowlists);
- trust-boundary issues, such as forged request IDs, `traceparent` headers or client IPs;
- unauthorised access to the runtime control endpoint.
