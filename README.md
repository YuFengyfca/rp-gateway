# Caufo Remote Communications

Self-hosted remote phone and SMS gateway for two independent devices:

- **TYYH** (`gsmgateway` / original device)
- **MI** (`xiaomi-gateway` / Xiaomi device)

The project provides the web phone and SMS interface, SIP/PBX routing, incoming-call notifications, Android gateway sources, and optional iOS client sources. Device identity and SIM slot selection remain separate.

## Repository layout

- `phone-gateway/` — web UI, SMS service, SIP/PBX helpers, deployment scripts, tests, and iOS sources.
- `device/android-sms-gateway/` — SMS gateway application source.
- `device/gsm2sip/` — Android GSM-to-SIP gateway source.
- `device/dontmove-kit/` — device bridge and diagnostic helpers.

## Safety

This repository intentionally excludes live credentials, VAPID keys, cookies, databases, server state, phone logs, APK/JAR build outputs, and device-specific diagnostics. Supply secrets through a private environment file or a secrets manager; never commit them.

## Install outline

1. Install the required Android, Java, Swift, Python, Asterisk, and SIP dependencies for the target platform.
2. Build the selected device application from `device/`.
3. Configure the server from the reviewed examples under `phone-gateway/`; fill credentials locally.
4. Deploy the web assets and verify Asterisk can read its private configuration as the `asterisk` user.
5. Register TYYH and MI independently, then verify SIP registration, SMS persistence, call routing, notification delivery, and recovery.

The production setup requires current server addresses, credentials, certificates, VAPID keys, and device permissions. Those values are deliberately not part of this repository.

## License

This repository contains project code plus components with their own license notices. Review `phone-gateway/voice/THIRD_PARTY_NOTICES.txt` and the upstream notices under `device/` before redistribution.
