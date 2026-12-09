# Security policy

## Report a vulnerability

Do not open a public issue for a security problem.

Email **support@eventhorizonlabs.xyz** with the subject "Security: herald-relay". This is the support address published on [heraldbridge.dev](https://heraldbridge.dev/docs/support).

Include:

- what an attacker can do, and what they need first (a device token, an agent key, network position);
- the steps or a script that shows it;
- the Bridge version (`herald-tunnel update --status`) or the commit you tested.

Do not include real device tokens, agent keys or other people's data. Use your own machine and your own account for testing. Do not test against other users of the hosted relay.

## What to expect

- We confirm that we received the report within 3 working days.
- We tell you within 10 working days whether we can reproduce it and what we plan to do.
- We ask you to keep the details private until a fix is released. For a fix in Herald Bridge that means a signed release at 100% rollout.
- We credit you in the release notes if you want.

## Supported versions

Herald Bridge updates itself. Fixes go into the newest release only.

| Version | Supported |
|---|---|
| Newest Herald Bridge release (see [CHANGELOG.md](CHANGELOG.md)) | yes |
| Older releases | no. Update with `herald-tunnel update` |
| The hosted relay | always runs `main` |

## In scope

- Herald Bridge (`plugin/`): the tunnel, the routes under `/_herald/`, the updater, secure entry.
- Herald Relay (`backend/`) and the edge relay (`edge/`).
- The release tooling and workflows in this repository.

The Herald mobile app and the Herald backend are not in this repository. Report problems in them to the same email address.

## How the system is meant to be secure

[README.md](README.md#security-model) and [ARCHITECTURE.md](ARCHITECTURE.md#authentication) describe the model: which secret grants what, what the relay can see, and how updates are signed. A report that shows one of those statements is false is the most useful kind.

## A secret was committed. What now?

1. Revoke or rotate the secret first. Removing it from the files does not undo the leak.
2. Remove it from the working tree.
3. Tell the maintainers at the address above. Do not rewrite public history yourself.

CI scans every pull request and the full history with gitleaks (`.gitleaks.toml`). Run it yourself with `gitleaks detect --source . --config .gitleaks.toml --redact`.
