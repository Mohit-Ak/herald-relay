# Private notification previews

Run `herald-tunnel pair --private-push <phone-label>` in a private interactive
terminal on the computer that runs Bridge. Scan the QR with the updated app's
in-app scanner. The QR carries the agent credential and a new preview key;
never share it or open it in a browser. Use a separate label per phone and the
same label when re-pairing that phone. Re-pair replaces the previous key.

The app removes the key at unpair and asks Bridge to remove its copy. When
Bridge was offline at the time, revoke that copy from the local console with
`herald-tunnel forget-private-push <phone-label>`. No preview keys are sent
through the relay. The phone registers only an opaque key identifier.

This protocol was informed by the MIT-licensed Hermes Mobile App Connector
(see `THIRD_PARTY_HERMES_MOBILE_PUSH_LICENSE`). It uses Herald's existing
cryptography and restricted-file helpers. It protects the notification preview
from push transport, not output on the normal Herald run path. Currently the
Herald backend creates the preview and gives it to Bridge to encrypt, so the
backend and relay can still see the plaintext before that step.
